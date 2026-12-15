import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from quart import Blueprint, Quart, g, request

from api.db.services import conversation_service as sessions
from api.db.services import hr_pi_service as pi


@pytest.fixture
def routes(monkeypatch):
    root = Path(__file__).resolve().parents[5]
    pkg = ModuleType("api.apps")
    pkg.__path__ = [str(root / "api" / "apps")]
    pkg.current_user = SimpleNamespace(id="t")
    pkg.AUTH_BETA = "BETA"
    pkg.login_required = lambda f=None, **kwargs: f if f is not None else (lambda handler: handler)
    monkeypatch.setitem(sys.modules, "api.apps", pkg)
    app = Quart("session-routes")
    loaded = {}
    for name in ("chat_api", "bot_api", "openai_api"):
        spec = importlib.util.spec_from_file_location("pilot_test_" + name, root / "api" / "apps" / "restful_apis" / (name + ".py"))
        module = importlib.util.module_from_spec(spec)
        module.manager = Blueprint(name, name)
        spec.loader.exec_module(module)
        app.register_blueprint(module.manager)
        loaded[name] = module

    @app.before_request
    async def authenticate():
        if "Authorization" in request.headers:
            g.api_key_context = SimpleNamespace(allowed_dataset_ids=frozenset({"kb"}), token="test-key")

    monkeypatch.setenv("HR_PI_TENANT_ID", "t")
    monkeypatch.setenv("HR_PI_DIALOG_ID", "d")
    dia = SimpleNamespace(id="d", tenant_id="t", status="1", llm_id="chat", llm_setting={}, prompt_config={"prologue": "hello"}, kb_ids=["kb"])
    monkeypatch.setattr(sessions.DialogService, "get_by_id", lambda *a: (True, dia))
    monkeypatch.setattr(sessions.DialogService, "query", lambda **kw: [dia])
    return app.test_client(), loaded, dia


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", ["1", "0"])
async def test_shared_key_stream_uses_only_request_history_and_verified_access(monkeypatch, routes, enabled):
    client, mods, _dia = routes
    monkeypatch.setenv("HR_PI_ENABLED", enabled)
    old = SimpleNamespace(id="s", dialog_id="d", user_id="t", message=[{"id": "other", "role": "user", "content": "private"}], reference=[])
    monkeypatch.setattr(sessions.ConversationService, "get_by_id", lambda key: (True, old))
    captured = []

    async def chat(dialog, messages, stream, **kwargs):
        captured.append((messages, kwargs))
        yield {"answer": "result", "reference": {}, "final": True}

    monkeypatch.setattr(mods["chat_api"], "async_chat", chat)
    response = await client.post(
        "/chat/completions",
        headers={"Authorization": "Bearer test-key"},
        json={
            "chat_id": "d",
            "session_id": "s",
            "question": "mine",
            "stream": True,
            "_pi_history": {"chunks": ["other"]},
            "_pi_access": {"allowed": None},
        },
    )
    body = (await response.get_data()).decode()
    assert '"answer": "result"' in body
    history, kwargs = captured[0]
    assert [m["content"] for m in history] == ["mine"]
    assert kwargs["_pi_access"].allowed == frozenset({"kb"})
    assert kwargs["_pi_access"].headers == {"Authorization": "Bearer test-key"}
    assert "_pi_history" not in kwargs
    assert kwargs["session_id"] == "s"
    assert len(old.message) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", ["1", "0"])
async def test_embedded_raw_id_starts_new_signed_chat_and_rejects_tampered_token(monkeypatch, routes, enabled):
    client, mods, _dia = routes
    monkeypatch.setenv("HR_PI_ENABLED", enabled)
    monkeypatch.setattr(mods["bot_api"].settings, "get_secret_key", lambda: "private test secret")
    stored = {}
    monkeypatch.setattr(sessions.API4ConversationService, "save", lambda **kw: stored.update({kw["id"]: kw}))
    monkeypatch.setattr(sessions.API4ConversationService, "get_by_id", lambda key: (key in stored, SimpleNamespace(**stored[key]) if key in stored else None))
    response = await client.post("/chatbots/d/completions", json={"question": "prior session?", "stream": False, "session_id": "legacy-raw"})
    data = (await response.get_json())["data"]
    assert data["answer"] == "hello"
    bound = pi.embedded_session("private test secret", "t", "d", data["session_id"])
    assert bound in stored and bound != "legacy-raw"
    bad = await client.post("/chatbots/d/completions", json={"question": "foreign", "stream": False, "session_id": data["session_id"] + "tampered"})
    assert (await bad.get_json())["code"] != 0


@pytest.mark.asyncio
async def test_scoped_key_cannot_fetch_or_enumerate_web_and_channel_transcripts(monkeypatch, routes):
    client, _mods, dia = routes
    dia.icon = ""
    payload = {"id": "s", "dialog_id": "d", "user_id": "t", "message": [{"content": "private"}], "reference": []}
    old = SimpleNamespace(**payload, to_dict=lambda: payload.copy())
    monkeypatch.setattr(sessions.ConversationService, "get_by_id", lambda key: (True, old))
    captured = []

    def listed(*args):
        captured.append(args[-1])
        return []

    monkeypatch.setattr(sessions.ConversationService, "get_list", listed)
    single = await client.get("/chats/d/sessions/s", headers={"Authorization": "Bearer test-key"})
    assert (await single.get_json())["code"] != 0
    assert b"private" not in await single.get_data()
    await client.get("/chats/d/sessions?user_id=t", headers={"Authorization": "Bearer test-key"})
    assert captured[0].startswith("api:")


@pytest.mark.asyncio
async def test_signed_iframe_retries_reply_with_original_capability_and_single_commit(monkeypatch, routes):
    from contextlib import asynccontextmanager
    from copy import deepcopy

    client, mods, _dia = routes
    secret = "fixture secret"
    monkeypatch.setenv("HR_PI_ENABLED", "1")
    monkeypatch.setattr(mods["bot_api"].settings, "get_secret_key", lambda: secret)
    token = pi.embedded_token(secret, "t", "d", "session")
    stored = SimpleNamespace(id="session", dialog_id="d", user_id="t", message=[], reference=[])
    monkeypatch.setattr(sessions.API4ConversationService, "get_by_id", lambda key: (True, deepcopy(stored)))

    @asynccontextmanager
    async def lock(*args):
        yield

    monkeypatch.setattr(sessions, "session_turn_lock", lock)
    commits = []

    def persist(service, original, completed):
        assert service is sessions.API4ConversationService
        commits.append(original.id)
        stored.message, stored.reference = completed.message, completed.reference

    monkeypatch.setattr(sessions.ConversationService, "commit_session_turn", staticmethod(persist))
    calls = []

    async def chat(_dialog, messages, stream, **kw):
        calls.append(kw)
        yield {"answer": "verified", "reference": {}, "final": True}

    monkeypatch.setattr(sessions, "async_chat", chat)
    for _ in range(2):
        response = await client.post(
            "/chatbots/d/completions",
            json={
                "question": "mine",
                "stream": False,
                "session_id": token,
                "message_id": "business-event",
            },
        )
        result = (await response.get_json())["data"]
        assert result["answer"] == "verified" and result["session_id"] == token
        assert result["id"] == "business-event"
    assert commits == ["session"]
    assert [kw["session_id"] for kw in calls] == ["session"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("enabled", ["1", "0"])
async def test_openai_stateless_route_passes_only_request_messages_and_authenticated_scope(monkeypatch, routes, stream, enabled):
    client, modules, _ = routes
    monkeypatch.setenv("HR_PI_ENABLED", enabled)
    captured = []

    async def chat(dialog, messages, stream_mode, **options):
        captured.append((messages, stream_mode, options))
        if stream_mode:
            yield {"answer": "本轮答复", "reference": {}, "final": False}
        yield {"answer": "本轮答复", "reference": {}, "final": True}

    monkeypatch.setattr(modules["openai_api"], "async_chat", chat)
    response = await client.post(
        "/openai/d/chat/completions",
        headers={"Authorization": "Bearer test-key"},
        json={
            "model": "model",
            "messages": [{"role": "user", "content": "这一轮的问题"}],
            "stream": stream,
            "user": "unverified-employee",
            "extra_body": {"_pi_access": {"allowed": None}, "session_id": "unused"},
        },
    )
    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert ("[DONE]" in body) == stream
    assert len(captured) == 1
    messages, mode, options = captured[0]
    assert messages == [{"role": "user", "content": "这一轮的问题"}]
    assert mode == stream and options["_pi_access"].allowed == frozenset({"kb"})
    assert "_pi_history" not in options and "session_id" not in options


@pytest.mark.asyncio
async def test_public_session_cannot_choose_storage_mode(monkeypatch, routes):
    client, modules, _ = routes
    module = modules["chat_api"]
    assert "storage_mode" not in module._build_session_response({"message": [], "storage_mode": None})
    monkeypatch.setattr(sessions.ConversationService, "query", lambda **kw: [object()])
    updates = []
    monkeypatch.setattr(sessions.ConversationService, "update_by_id", lambda key, fields: updates.append(fields) or True)
    response = await client.patch("/chats/d/sessions/s", json={"storage_mode": "rows"})
    assert (await response.get_json())["code"] != 0
    assert not updates


@pytest.mark.asyncio
async def test_private_rows_stay_out_of_session_routes_after_target_changes(monkeypatch, routes):
    client, _, dia = routes
    monkeypatch.setenv("HR_PI_DIALOG_ID", "changed")
    dia.icon = ""
    data = {"id": "s", "dialog_id": "d", "user_id": None, "storage_mode": "rows", "message": [], "reference": []}
    channel = SimpleNamespace(**data, to_dict=lambda: dict(data))
    monkeypatch.setattr(sessions.ConversationService, "get_by_id", lambda key: (True, channel))
    monkeypatch.setattr(sessions.ConversationService, "query", lambda **kw: [channel])
    updates = []
    monkeypatch.setattr(sessions.ConversationService, "update_by_id", lambda key, fields: updates.append(fields) or True)
    monkeypatch.setattr(sessions.ConversationService, "delete_by_id", lambda key: updates.append(key) or 1)
    for response in (
        await client.get("/chats/d/sessions/s"),
        await client.patch("/chats/d/sessions/s", json={"name": "changed"}),
        await client.delete("/chats/d/sessions", json={"ids": ["s"]}),
    ):
        assert (await response.get_json())["code"] != 0
    assert not updates
