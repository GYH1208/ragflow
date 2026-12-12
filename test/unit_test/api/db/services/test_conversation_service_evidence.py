from contextlib import nullcontext
from types import SimpleNamespace

import api.db.services.conversation_service as conversation_module
from api.db.services.conversation_service import (
    ConversationService,
    structure_answer,
)


def test_structure_answer_records_message_id_on_reference():
    conv = SimpleNamespace(
        message=[],
        reference=[{"chunks": [], "doc_aggs": []}],
    )
    ans = {
        "answer": "回答",
        "reference": {"chunks": [{"id": "c1"}], "doc_aggs": []},
        "final": True,
    }

    structure_answer(conv, ans, "message-2", "conversation-1")

    assert conv.reference[-1]["message_id"] == "message-2"


def test_merge_updates_only_matching_reference():
    references = [
        {"message_id": "message-1", "chunks": [{"id": "old"}]},
        {"message_id": "message-2", "chunks": [{"id": "new"}]},
    ]

    updated, found = ConversationService._merge_reference_evidence(
        references,
        "message-1",
        ["old", "old"],
    )

    assert found is True
    assert updated[0]["used_chunk_ids"] == ["old"]
    assert "used_chunk_ids" not in updated[1]
    assert "used_chunk_ids" not in references[0]


def test_merge_never_guesses_last_reference_when_message_is_missing():
    updated, found = ConversationService._merge_reference_evidence(
        [{"chunks": [{"id": "legacy"}]}],
        "missing",
        ["legacy"],
    )

    assert found is False
    assert updated == [{"chunks": [{"id": "legacy"}]}]


class _IdField:
    def __eq__(self, value):
        return value


class _Select:
    def __init__(self, model):
        self.model = model

    def where(self, conversation_id):
        self.conversation_id = conversation_id
        return self

    def for_update(self):
        self.model.for_update_called = True
        return self

    def first(self):
        return self.model.row


class _Update:
    def __init__(self, model, payload):
        self.model = model
        self.payload = payload

    def where(self, conversation_id):
        self.conversation_id = conversation_id
        return self

    def execute(self):
        self.model.saved_reference = self.payload["reference"]
        return 1


class _ConversationModel:
    id = _IdField()
    row = None
    saved_reference = None
    for_update_called = False

    @classmethod
    def select(cls):
        return _Select(cls)

    @classmethod
    def update(cls, **payload):
        return _Update(cls, payload)


class _ConversationService(ConversationService):
    model = _ConversationModel


def _update_reference_evidence(
    conversation_id,
    message_id,
    used_chunk_ids,
):
    method = ConversationService.update_reference_evidence.__wrapped__
    return method(
        _ConversationService,
        conversation_id,
        message_id,
        used_chunk_ids,
    )


def test_update_reference_evidence_locks_and_preserves_concurrent_reference(
    monkeypatch,
):
    monkeypatch.setattr(conversation_module.DB, "atomic", nullcontext)
    _ConversationModel.row = SimpleNamespace(
        reference=[
            {"message_id": "message-1", "chunks": [{"id": "c1"}]},
            {"message_id": "message-2", "chunks": [{"id": "c2"}]},
            {
                "message_id": "message-3",
                "chunks": [{"id": "concurrent"}],
            },
        ]
    )
    _ConversationModel.saved_reference = None
    _ConversationModel.for_update_called = False

    assert (
        _update_reference_evidence(
            "conversation-1",
            "message-1",
            ["c1"],
        )
        is True
    )

    assert _ConversationModel.for_update_called is True
    assert _ConversationModel.saved_reference[2] == {
        "message_id": "message-3",
        "chunks": [{"id": "concurrent"}],
    }
    assert _ConversationModel.saved_reference[0]["used_chunk_ids"] == ["c1"]


def test_update_reference_evidence_does_not_write_when_message_is_missing(
    monkeypatch,
):
    monkeypatch.setattr(conversation_module.DB, "atomic", nullcontext)
    _ConversationModel.row = SimpleNamespace(
        reference=[
            {"message_id": "message-1", "chunks": [{"id": "c1"}]},
        ]
    )
    _ConversationModel.saved_reference = None

    assert (
        _update_reference_evidence(
            "conversation-1",
            "missing",
            ["c1"],
        )
        is False
    )
    assert _ConversationModel.saved_reference is None


def test_channel_claims_order_each_sender_and_merge_interleaved_answers(monkeypatch):
    monkeypatch.setattr(conversation_module.DB, "atomic", nullcontext)
    state = SimpleNamespace(id="group", message=[{"role": "user", "content": "old unowned"}], reference=[])
    state.save = lambda only: 1
    _ConversationModel.row = state
    _ConversationModel.message = "message"
    _ConversationModel.reference = "reference"

    def claim(actor, event, attempt):
        message = {"role": "user", "content": event, "id": attempt, "sender_id": actor, "business_id": event}
        return ConversationService.claim_channel_turn.__wrapped__(_ConversationService, "group", message, attempt)

    def commit(actor, turn, attempt):
        return ConversationService.finish_channel_turn.__wrapped__(
            _ConversationService, "group", actor, turn, attempt,
            {"role": "assistant", "content": "answer " + turn, "id": turn}, {"message_id": turn, "chunks": []},
        )

    assert claim("a", "first", "t1")[0] == "run"
    assert claim("a", "first", "retry")[0] == "skip"
    assert claim("a", "second", "t2")[0] == "wait"
    assert claim("b", "first", "b1")[0] == "run"
    assert commit("b", "b1", "b1")
    assert not commit("b", "t1", "t1")
    assert commit("a", "t1", "t1")
    assert claim("a", "second", "t2")[0] == "wait"  # The previous reply is being delivered.
    ConversationService.release_channel_turn.__wrapped__(_ConversationService, "group", "t1", "t1")
    status, messages, refs = claim("a", "second", "t2")
    assert status == "run"
    assert messages[-1]["id"] == "t2"
    assert any(m.get("content") == "answer t1" for m in messages)
    assert not commit("a", "t1", "t1")
    assert [r["message_id"] for r in state.reference] == ["t1", "b1"]
    assert [m.get("sender_id") for m in state.message if m["role"] == "assistant"] == ["a", "b"]
    assert claim("a", "first", "late")[0] == "skip"
    assert len([m for m in state.message if m.get("business_id") == "first" and m.get("role") == "user"]) == 2


def test_channel_expired_claim_can_resume_without_publishing_two_final_replies(monkeypatch):
    now = [1000]
    monkeypatch.setattr(conversation_module.time, "time", lambda: now[0])
    monkeypatch.setattr(conversation_module.DB, "atomic", nullcontext)
    state = SimpleNamespace(message=[], reference=[], save=lambda only: 1)
    _ConversationModel.row = state
    _ConversationModel.message = "message"
    _ConversationModel.reference = "reference"
    user = {"role": "user", "content": "q", "sender_id": "a", "business_id": "e", "id": "first"}
    claim = ConversationService.claim_channel_turn.__wrapped__
    finish = ConversationService.finish_channel_turn.__wrapped__
    assert claim(_ConversationService, "group", user, "first")[0] == "run"
    now[0] += ConversationService.CHANNEL_CLAIM_SECONDS + 1
    assert claim(_ConversationService, "group", dict(user, id="retry"), "retry")[1][-1]["id"] == "first"
    assert not finish(_ConversationService, "group", "a", "first", "first", {}, {})
    assert finish(_ConversationService, "group", "a", "first", "retry", {}, {})
    now[0] += ConversationService.CHANNEL_CLAIM_SECONDS + 1
    assert claim(_ConversationService, "group", user, "late")[0] == "skip"
    assert len(state.message) == 2
