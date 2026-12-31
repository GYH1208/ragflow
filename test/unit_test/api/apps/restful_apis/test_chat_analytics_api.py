import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from common.constants import RetCode


class _DummyManager:
    def route(self, *_args, **_kwargs):
        return lambda function: function


def _run(awaitable):
    return asyncio.run(awaitable)


@pytest.fixture()
def chat_analytics_api_module(monkeypatch):
    apps_stub = ModuleType("api.apps")
    apps_stub.current_user = SimpleNamespace(id="admin", is_superuser=True)
    apps_stub.AUTH_JWT = "JWT"

    def login_required(*, auth_types):
        assert auth_types == [apps_stub.AUTH_JWT]
        return lambda function: function

    apps_stub.login_required = login_required
    monkeypatch.setitem(sys.modules, "api.apps", apps_stub)
    module_path = Path(__file__).resolve().parents[5] / "api" / "apps" / "restful_apis" / "chat_analytics_api.py"
    spec = importlib.util.spec_from_file_location("test_chat_analytics_api_unit", module_path)
    module = importlib.util.module_from_spec(spec)
    module.manager = _DummyManager()
    spec.loader.exec_module(module)
    return module


def _empty_dashboard():
    return {
        "total_count": 0,
        "last_30_days_count": 0,
        "today_count": 0,
        "trend": [],
        "assistants": [],
        "assistant_options": [],
    }


@pytest.mark.parametrize("flags", [{"is_superuser": False}, {}])
def test_chat_analytics_denies_non_admin_before_reading_data(chat_analytics_api_module, monkeypatch, flags):
    module = chat_analytics_api_module
    monkeypatch.setattr(module, "current_user", SimpleNamespace(id="user-1", **flags))
    monkeypatch.setattr(module, "request", SimpleNamespace(args={}))
    monkeypatch.setattr(module.UserTenantService, "query", lambda **kwargs: pytest.fail("Unexpected tenant lookup"))
    monkeypatch.setattr(module.ChatAnalyticsService, "dashboard", lambda **kwargs: pytest.fail("Unexpected analytics query"))

    result = _run(module.chat_analytics())

    assert result["code"] == RetCode.FORBIDDEN
    assert "data" not in result


def test_chat_analytics_uses_current_tenant_and_defaults(chat_analytics_api_module, monkeypatch):
    module = chat_analytics_api_module
    seen = {}
    monkeypatch.setattr(
        module.UserTenantService,
        "query",
        lambda **kwargs: [SimpleNamespace(tenant_id="tenant-1")],
    )

    def dashboard(**kwargs):
        seen.update(kwargs)
        return _empty_dashboard()

    monkeypatch.setattr(module.ChatAnalyticsService, "dashboard", dashboard)
    monkeypatch.setattr(module, "request", SimpleNamespace(args={}))

    result = _run(module.chat_analytics())

    assert result["code"] == 0
    assert result["data"]["total_count"] == 0
    assert seen["tenant_id"] == "tenant-1"
    assert seen["dialog_id"] is None
    assert seen["granularity"] == "day"
    assert seen["from_date"].time().isoformat() == "00:00:00"
    assert seen["to_date"].time().isoformat() == "23:59:59.999999"
    assert (seen["to_date"].date() - seen["from_date"].date()).days == 29


@pytest.mark.parametrize(
    "args",
    [
        {"granularity": "hour"},
        {"from_date": "bad"},
        {"from_date": "2026-09-25", "to_date": "2026-09-24"},
    ],
)
def test_chat_analytics_rejects_invalid_params(chat_analytics_api_module, monkeypatch, args):
    module = chat_analytics_api_module
    monkeypatch.setattr(module, "request", SimpleNamespace(args=args))

    result = _run(module.chat_analytics())

    assert result["code"] == RetCode.DATA_ERROR


def test_chat_analytics_rejects_assistant_outside_tenant(chat_analytics_api_module, monkeypatch):
    module = chat_analytics_api_module
    monkeypatch.setattr(
        module.UserTenantService,
        "query",
        lambda **kwargs: [SimpleNamespace(tenant_id="tenant-1")],
    )
    monkeypatch.setattr(
        module.ChatAnalyticsService,
        "dashboard",
        lambda **kwargs: (_ for _ in ()).throw(ValueError("Chat assistant not found")),
    )
    monkeypatch.setattr(
        module,
        "request",
        SimpleNamespace(args={"dialog_id": "other-tenant-dialog"}),
    )

    result = _run(module.chat_analytics())

    assert result["code"] == RetCode.DATA_ERROR
    assert result["message"] == "Chat assistant not found"
    assert "data" not in result


def test_mcp_analytics_never_reads_counts_for_non_superuser(chat_analytics_api_module, monkeypatch):
    module = chat_analytics_api_module
    monkeypatch.setattr(module, "current_user", SimpleNamespace(id="user-1", is_superuser=False))
    monkeypatch.setattr(module.MCPAnalyticsService, "dashboard", lambda: pytest.fail("Global counts must not be read"))
    result = _run(module.mcp_analytics())
    assert result["code"] == 0
    assert result["data"] == {"authorized": False}


def test_mcp_analytics_returns_counts_only_to_superuser(chat_analytics_api_module, monkeypatch, tmp_path):
    module = chat_analytics_api_module
    monkeypatch.setattr(module, "current_user", SimpleNamespace(id="admin", is_superuser=True))
    path = tmp_path / "counts.json"
    path.write_text('{"ragflow_retrieval": 4, "get_document_chunks": 2}')
    monkeypatch.setenv("RAGFLOW_MCP_ANALYTICS_COUNTS_FILE", str(path))
    result = _run(module.mcp_analytics())
    assert result["code"] == 0
    assert result["data"]["authorized"] is True
    assert result["data"]["total_count"] == 6
