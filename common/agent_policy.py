"""Host policy shared by the API, admin service and background workers."""

from pathlib import Path

DISABLE_AGENTS_FILE = Path("/etc/ragflow/disable-agents")
USER_DISABLE_AGENTS_FILE = Path.home() / ".config" / "ragflow" / "disable-agents"
DISABLED_MESSAGE = "Agent workflows and code execution are disabled on this server."
_RESTRICTED_ROUTES = (
    "/api/v1/agents",
    "/api/v1/agents_openai",
    "/api/v1/agentbots",
    "/v1/canvas",
    "/api/v1/admin/sandbox",
    "/api/v1/admin/users/<username>/agents",
)


def agents_disabled() -> bool:
    for marker in (DISABLE_AGENTS_FILE, USER_DISABLE_AGENTS_FILE):
        try:
            marker.stat()
        except FileNotFoundError:
            continue
        except OSError:
            # Fail closed if the operator's policy cannot be read.
            return True
        return True
    return False


def blocks_agent_route(rule: str) -> bool:
    # Chat messages use this read-only route to download existing documents.
    if rule == "/api/v1/agents/attachments/<attachment_id>/download":
        return False
    return any(rule == root or rule.startswith(root + "/") for root in _RESTRICTED_ROUTES) and agents_disabled()


def require_agent_execution() -> None:
    if agents_disabled():
        raise PermissionError(DISABLED_MESSAGE)
