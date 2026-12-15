from contextlib import nullcontext
from types import SimpleNamespace

import peewee
import pytest

import api.db.services.conversation_service as conversation_module
from api.db.db_models import Conversation
from api.db.services.conversation_service import (
    ConversationService,
    structure_answer,
)
from api.utils.json_encode import json_dumps


@pytest.fixture
def channel_db(monkeypatch):
    db = peewee.SqliteDatabase(":memory:")
    monkeypatch.setattr(conversation_module, "DB", db)
    monkeypatch.setattr(peewee.ModelSelect, "for_update", lambda self: self)
    with db.bind_ctx([Conversation]), db.connection_context():
        db.create_tables([Conversation])
        yield db


def _long_private_history():
    messages, refs = [], [{"legacy": True}]
    for i in range(157):
        mid = str(i)
        messages.append({"role": "user", "sender_id": "s", "business_id": f"event-{mid}", "id": mid, "content": "问题", "turn_status": "finished"})
        messages.append({"role": "assistant", "sender_id": "s", "id": mid, "content": "答复[ID:0]"})
        refs.append({"message_id": mid, "chunks": [{"id": mid, "content": "资料" * 2300}]})
    assert len(json_dumps(refs)) > 4 * 1024 * 1024
    Conversation.create(id="active", dialog_id="hr", user_id="owner", name="channel:bot:s", message=messages, reference=refs)
    return messages, refs


def _private_claim(business_id="new"):
    return ConversationService.claim_channel_turn.__wrapped__(
        ConversationService, "active",
        {"role": "user", "id": "current", "sender_id": "s", "chat_type": "p2p", "business_id": business_id, "content": "追问"},
        "current",
    )


def test_private_turn_pages_keep_history_and_deduplicate_archived_messages(channel_db):
    original_messages, original_refs = _long_private_history()
    status, messages, refs = _private_claim()
    assert status == "run"
    assert len(json_dumps([messages, refs])) < 1024 * 1024
    assert messages[-9:-1] == original_messages[-8:]
    assert refs[-4:] == original_refs[-4:]
    pages = list(Conversation.select().where(Conversation.id != "active").order_by(peewee.SQL("rowid")))
    assert pages and all(p.dialog_id == "hr" and p.user_id == "owner" for p in pages)
    assert all(len(json_dumps([p.message, p.reference])) < 1536 * 1024 for p in pages)
    assert [m for p in pages for m in p.message] + messages[:-1] == original_messages
    assert [r for p in pages for r in p.reference] + refs == original_refs
    assert ConversationService.finish_channel_turn.__wrapped__(
        ConversationService, "active", "s", "current", "current", {"content": "答案"}, {"chunks": [{"id": "new"}]},
    )
    ConversationService.release_channel_turn.__wrapped__(ConversationService, "active", "current", "current")
    assert _private_claim("event-0")[0] == "skip"
    active = Conversation.get_by_id("active")
    assert active.message[-1]["content"] == "答案"
    assert active.reference[-1]["message_id"] == "current"


def test_private_history_rollover_is_atomic(channel_db, monkeypatch):
    before = _long_private_history()
    save = Conversation.save

    def fail_active(self, *args, **kwargs):
        if self.id == "active":
            raise RuntimeError("active write failed")
        return save(self, *args, **kwargs)

    monkeypatch.setattr(Conversation, "save", fail_active)
    with pytest.raises(RuntimeError, match="active write failed"):
        _private_claim()
    assert Conversation.select().count() == 1
    active = Conversation.get_by_id("active")
    assert (active.message, active.reference) == before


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
    status, queued, _ = claim("a", "second", "t2")
    assert status == "wait" and [m["id"] for m in queued] == ["t2"]
    assert claim("b", "first", "b1")[0] == "run"
    assert commit("b", "b1", "b1")
    assert not commit("b", "t1", "t1")
    assert commit("a", "t1", "t1")
    status, queued, _ = claim("a", "second", "t2")  # The previous reply is being delivered.
    assert status == "wait" and [m["id"] for m in queued] == ["t2"]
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


def test_interrupted_turn_can_resume_and_does_not_pollute_the_next_question(channel_db):
    Conversation.create(id="active", dialog_id="hr", name="channel:bot:s", message=[], reference=[])
    release = ConversationService.release_channel_turn.__wrapped__
    assert _private_claim()[0] == "run"
    release(ConversationService, "active", "current", "current")
    stopped = Conversation.get_by_id("active").message[0]
    assert stopped["turn_status"] == "interrupted" and "claim_id" not in stopped

    claim = ConversationService.claim_channel_turn.__wrapped__
    status, messages, _ = claim(ConversationService, "active", dict(stopped, id="retry"), "retry")
    assert status == "run" and len(messages) == 1 and messages[0]["id"] == "current"
    release(ConversationService, "active", "current", "retry")
    followup = dict(stopped, id="next", content="另一件事", business_id="next-event")
    status, messages, _ = claim(ConversationService, "active", followup, "next")
    assert status == "run" and [m["content"] for m in messages] == ["另一件事"]
    assert claim(ConversationService, "active", dict(stopped, id="late"), "late")[0] == "skip"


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
