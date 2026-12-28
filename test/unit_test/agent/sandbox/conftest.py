import pytest

from common import agent_policy


@pytest.fixture(autouse=True)
def agent_policy_file(tmp_path, monkeypatch):
    """Keep sandbox unit tests independent of the host's policy."""
    marker = tmp_path / "disable-agents"
    monkeypatch.setattr(agent_policy, "DISABLE_AGENTS_FILE", marker)
    return marker
