import pytest

from agent.sandbox.providers.local import LocalProvider
from common import agent_policy


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/agents",
        "/api/v1/agents/id/webhook",
        "/api/v1/agents/id/components/node/debug",
        "/api/v1/agents_openai/id/chat/completions",
        "/api/v1/agentbots/id/completions",
        "/v1/canvas/run",
        "/api/v1/admin/sandbox/config",
        "/api/v1/admin/sandbox/test",
        "/api/v1/admin/users/<username>/agents",
    ],
)
def test_block_agent_routes_only_when_disabled(agent_policy_file, path):
    assert not agent_policy.blocks_agent_route(path)
    agent_policy_file.touch()
    assert agent_policy.blocks_agent_route(path)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/chats",
        "/api/v1/datasets",
        "/api/v1/agents-other",
        "/api/v1/admin/ping",
        "/api/v1/admin/users/<username>/datasets",
        "/api/v1/chatbots/id/completions",
        "/api/v1/agents/attachments/<attachment_id>/download",
    ],
)
def test_non_agent_routes_still_available(agent_policy_file, path):
    agent_policy_file.touch()
    assert not agent_policy.blocks_agent_route(path)


def test_user_policy_disables_execution_independently(agent_policy_file):
    agent_policy.USER_DISABLE_AGENTS_FILE.touch()
    assert agent_policy.blocks_agent_route("/v1/canvas/run")
    with pytest.raises(PermissionError):
        agent_policy.require_agent_execution()
    agent_policy_file.touch()
    agent_policy.USER_DISABLE_AGENTS_FILE.unlink()
    assert agent_policy.agents_disabled()


def test_local_provider_cannot_initialize_or_reuse_an_instance(agent_policy_file, tmp_path):
    provider = LocalProvider()
    provider.initialize({"work_dir": str(tmp_path / "local")})
    instance = provider.create_instance()
    agent_policy_file.touch()
    with pytest.raises(PermissionError):
        LocalProvider().initialize({"work_dir": str(tmp_path / "blocked")})
    assert not (tmp_path / "blocked").exists()
    assert not provider.health_check()
    with pytest.raises(PermissionError):
        provider.create_instance()
    with pytest.raises(PermissionError):
        provider.execute_code(instance.instance_id, "", "python")
    assert provider.destroy_instance(instance.instance_id)


def test_no_sandbox_dispatch(agent_policy_file, monkeypatch):
    from agent.sandbox import client

    agent_policy_file.touch()
    monkeypatch.setattr(client, "get_provider_manager", lambda: pytest.fail("unexpected provider lookup"))
    with pytest.raises(PermissionError):
        client.execute_code("")


def test_block_workflows_and_code_before_loading_or_dispatch(agent_policy_file, monkeypatch):
    from agent.canvas import Canvas, Graph
    from agent.tools.code_exec import CodeExec

    agent_policy_file.touch()
    monkeypatch.setattr(Graph, "load", lambda self: pytest.fail("unexpected workflow load"))
    with pytest.raises(PermissionError):
        Canvas("{}")
    with pytest.raises(PermissionError):
        CodeExec._execute_code(None, "python", "", {})
