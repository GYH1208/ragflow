import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest

from api.db.services import conversation_service as sessions
from api.db.services import hr_pi_service as pi


def question(key, content):
    return {"id": key, "role": "user", "content": content}


@pytest.fixture
def setup_turn(monkeypatch):
    saved = SimpleNamespace(id="s", dialog_id="d", user_id="u", message=[], reference=[])
    lock = asyncio.Lock()
    calls = []

    @asynccontextmanager
    async def local_lock(*args):
        async with lock:
            yield

    monkeypatch.setattr(sessions, "session_turn_lock", local_lock, raising=False)
    monkeypatch.setattr(sessions.ConversationService, "get_by_id", lambda _: (True, deepcopy(saved)))

    def persist(service, original, conv):
        assert saved.message == original.message and saved.reference == original.reference
        saved.message, saved.reference = deepcopy(conv.message), deepcopy(conv.reference)

    monkeypatch.setattr(sessions.ConversationService, "commit_session_turn", staticmethod(persist), raising=False)
    dia = SimpleNamespace(id="d", tenant_id="t", kb_ids=["kb"])
    monkeypatch.setenv("HR_PI_DIALOG_ID", "d")
    monkeypatch.setenv("HR_PI_TENANT_ID", "t")
    monkeypatch.setenv("HR_PI_ENABLED", "1")

    async def chat(dia, messages, stream, **kw):
        calls.append(([m["content"] for m in messages], kw))
        await asyncio.sleep(0.01)
        yield {"answer": "partial", "final": False, "reference": {}}
        yield {"answer": messages[-1]["content"] + " answer", "final": True, "reference": {}}

    async def run(messages, *, base=None, replace=False, access=None, model=chat):
        base = deepcopy(saved) if base is None else base
        return [item async for item in sessions.ConversationService.session_answers(dia, base, messages, True, replace=replace, access=access or pi.Access(), chat=model)]

    return saved, calls, run


@pytest.mark.asyncio
async def test_competing_turns_refresh_history_and_retries_do_not_append_twice(setup_turn):
    saved, calls, run = setup_turn
    original = deepcopy(saved)
    first, second = question("1", "first"), question("2", "second")
    await asyncio.gather(run([first], base=original, replace=True), run([second], base=original, replace=True))
    assert calls[1][0] == ["first", "first answer", "second"]
    assert [m["id"] for m in saved.message] == ["1", "1", "2", "2"]
    replay = await run([second])
    assert replay[-1]["answer"] == "second answer"
    assert len(calls) == 2
    assert len(saved.reference) == 2


@pytest.mark.asyncio
async def test_edit_discards_old_sources_and_failure_keeps_original_branch(setup_turn):
    saved, calls, run = setup_turn
    await run([question("1", "first")])
    before = deepcopy(saved)

    async def failed(*a, **kw):
        yield {"answer": "partial", "final": False, "reference": {}}
        raise ValueError("interrupted")

    with pytest.raises(ValueError, match="interrupted"):
        await run([question("2", "edit")], replace=True, model=failed)
    assert saved == before
    await run([question("2", "edit")], replace=True)
    assert [m["id"] for m in saved.message] == ["2", "2"]
    assert [r["message_id"] for r in saved.reference] == ["2"]
    with pytest.raises(ValueError, match="changed"):
        await run([question("3", "stale edit")], base=before, replace=True)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_shared_api_uses_request_only_on_rollback(setup_turn, monkeypatch):
    _saved, calls, run = setup_turn
    await run([question("1", "private")])
    monkeypatch.delenv("HR_PI_ENABLED")
    await run([question("2", "stateless")], access=pi.Access(allowed=frozenset({"kb"}), api_caller=True))
    assert calls[-1][0] == ["stateless"]
    assert not calls[-1][1].get("_pi_history", pi.PiHistory()).chunks


@pytest.mark.asyncio
async def test_direct_legacy_api_target_rejects_dataset_extension_before_session_load(monkeypatch):
    dialog = SimpleNamespace(id="d", tenant_id="t", kb_ids=["granted"])
    monkeypatch.setattr(sessions.DialogService, "query", lambda **kwargs: [dialog])
    monkeypatch.setenv("HR_PI_TENANT_ID", "t")
    monkeypatch.setenv("HR_PI_DIALOG_ID", "d")
    with pytest.raises(ValueError, match="Datasets must belong"):
        await anext(sessions.async_completion("t", "d", "question", session_id="legacy", kb_ids=["unbound"]))
    assert dialog.kb_ids == ["granted"]


@pytest.mark.asyncio
async def test_disconnect_after_partial_does_not_commit(setup_turn):
    saved, _calls, run = setup_turn
    original = deepcopy(saved)

    async def partial(dialog, messages, stream, **kwargs):
        yield {"answer": "still generating", "final": False, "reference": {}}
        yield {"answer": "done", "final": True, "reference": {}}

    stream = sessions.ConversationService.session_answers(
        SimpleNamespace(id="d", tenant_id="t", kb_ids=["kb"]),
        original,
        [question("a", "pending")],
        True,
        access=pi.Access(),
        chat=partial,
    )
    assert not (await anext(stream))["final"]
    await stream.aclose()
    assert saved == original
    await run([question("a", "pending")])
    assert len(saved.reference) == 1
