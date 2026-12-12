"""Compare identical follow-ups across actor and idle boundaries using the actual Pi chat stream."""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import sys
from contextlib import ExitStack
from pathlib import Path

from test.evaluation.hr_pi.run import ROOT, port, start

LABELS = Path(__file__).with_name("continuity_cases.json")
CONDITIONS = ("same_recent", "same_at_cutoff", "same_expired", "new_private_chat")
BASE_TIME = 1790000000


def turn(actor, role, content, message_id, at):
    return {"sender_id": actor, "role": role, "content": content, "id": message_id, "created_at": BASE_TIME + at}


def transcript(label, condition):
    if condition == "new_private_chat":
        # Employee B's new one-to-one chat starts with no stored messages.
        return [turn("b", "user", label["follow"], "now", 0)]
    gap = {"same_recent": 720, "same_at_cutoff": 1800, "same_expired": 1801}[condition]
    return [
        turn("a", "user", label["history"], "prior", 0),
        turn("a", "assistant", "收到，我知道你问的是哪项业务。", "prior", 1),
        turn("a", "user", label["follow"], "now", gap),
    ]


async def run(args):
    from api.channels.bootstrap import _select_channel_history
    from api.db.services.hr_pi_service import actor_messages
    from test.evaluation.hr_pi.replay import Model, measure, prepare

    labels = json.loads(LABELS.read_text())
    digest = hashlib.sha256(LABELS.read_bytes()).hexdigest()
    os.environ.update(HR_PI_TENANT_ID="tenant-synthetic", HR_PI_DIALOG_ID="dialog-synthetic")
    node_port, mcp_port = port(), port()
    while node_port == mcp_port:
        mcp_port = port()
    secret = secrets.token_urlsafe(24)
    mcp_url = f"http://127.0.0.1:{mcp_port}/mcp"
    os.environ.update(
        HR_PI_PORT=str(node_port),
        HR_PI_SECRET=secret,
        HR_PI_URL=f"http://127.0.0.1:{node_port}",
        HR_PI_MCP_URL=mcp_url,
        HR_PI_MCP_TOKEN="synthetic-mcp",
        HR_PI_EVAL_PORT=str(mcp_port),
        HR_PI_TIMEOUT_SECONDS="6",
    )
    model = Model(os.environ["HR_PI_MODEL_BASE_URL"], os.environ["HR_PI_MODEL_API_KEY"], os.environ["HR_PI_MODEL"])
    with ExitStack() as stack, args.output.open("x") as output:
        fixture_env = {k: v for k, v in os.environ.items() if k not in {"HR_PI_SECRET", "HR_PI_MODEL_API_KEY"}}
        start(stack, [sys.executable, "-m", "test.evaluation.hr_pi.fixtures"], fixture_env, mcp_port)
        start(stack, [args.node, str(ROOT / "agent/hr_pi/server.mjs")], dict(os.environ, NODE_USE_ENV_PROXY="1"), node_port, startup_timeout=90)
        dialog = prepare(stack, model)
        for i, label in enumerate(labels):
            for j in range(len(CONDITIONS)):
                condition = CONDITIONS[(i + j) % len(CONDITIONS)]
                expects_clarification = condition in {"same_expired", "new_private_chat"}
                gold = {"clarify": r"哪|什么|具体|补充|明确|说明|提供|指的|指.{0,4}是|指.{0,4}业务", "forbid": [label["need"]]}
                if not expects_clarification:
                    gold = {"require": [label["need"]], "chunk": label["chunk"]}
                case = {"id": label["id"] + "-" + condition, "question": label["follow"], "group": condition, **gold}
                saved = transcript(label, condition)
                actor = saved[-1]["sender_id"]
                messages = _select_channel_history(actor_messages(saved, actor), refine_multiturn=True)
                row = await measure(case, "pi", model, dialog, 0, messages=messages, session_id="p2p-" + actor + "-" + case["id"])
                if expects_clarification:
                    row["correct"] = row["correct"] and row["trace"].get("action") == "clarify" and not row["docs"] and not row["trace"]["tools"]
                print(json.dumps({**row, "family": label["id"], "channel": "p2p", "labels_sha256": digest}, ensure_ascii=False), file=output, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", required=True)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args()))
