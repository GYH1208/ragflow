"""Run the two virtual employees' private WeCom protocol trials with a live configured Qwen."""

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test.evaluation.hr_pi.media_cases import SEQUENCES
from test.evaluation.hr_pi.run import port, start

PLACEHOLDER = "正在查询知识库，请稍候…"
PROVIDER_FAILURE = re.compile(r"暂时无法完成|未完成.*稍后|判断超时|\*\*ERROR|本次未能确认对应事项|未生成有效回答")
INTERNAL = re.compile(r"<(?:/?retrieving|/?think)>|\[ID:\d+\]")


class PrivateStore:
    """Isolated per-recipient storage standing in for MySQL. Every turn arrives through the bot."""

    def __init__(self):
        self.records = {}

    def get(self, dialog_id, account, chat_id):
        assert account == "sim-bot" and chat_id in ("virtual-A", "virtual-B")
        data = self.records.setdefault(chat_id, SimpleNamespace(id=chat_id, message=[], reference=[]))
        return deepcopy(data)

    def claim(self, chat_id, message, attempt):
        rec = self.records[chat_id]
        assert message["sender_id"] == chat_id
        rec.message.append(deepcopy(message))
        return "run", deepcopy(rec.message), deepcopy(rec.reference)

    def finish(self, chat_id, sender, turn, attempt, answer, reference):
        rec = self.records[chat_id]
        assert rec.message[-1]["id"] == turn and sender == chat_id
        rec.message.append(dict(deepcopy(answer), id=turn, role="assistant", sender_id=sender))
        rec.reference.append(dict(deepcopy(reference), message_id=turn))
        return True

    def evidence(self, chat_id, turn, used):
        for row in self.records[chat_id].reference:
            if row["message_id"] == turn:
                row["used_chunk_ids"] = list(used)
                return True
        return False


def score(case, peer, store, trace):
    events = peer.events
    chat = "virtual-" + case.actor
    refs = store.records.get(chat)
    ref = refs.reference[-1] if refs and refs.reference else {}
    chunks = ref.get("chunks", [])
    docs = sorted({row["document_id"] for row in chunks})
    stored_answer = refs.message[-1]["content"] if refs and refs.message else ""
    markers = [int(m) for m in re.findall(r"\[(?:ID:)?(\d+)\]", stored_answer)]
    cited_docs = sorted({chunks[m]["document_id"] for m in markers if m < len(chunks)})
    texts = [e for e in events if e["type"] == "text"]
    finals = [e for e in texts if e["finish"]]
    answer = finals[-1]["text"] if finals else ""
    media = [e for e in events if e["type"] != "text"]
    usable = [e for e in texts if e["text"] != PLACEHOLDER and re.search(r"[\w\u4e00-\u9fff]", INTERNAL.sub("", e["text"]))]
    requested = [("image", case.image)] if case.image else []
    if case.file:
        requested.append(("file", case.file))
    images = [e["byte_source"] for e in media if e["type"] == "image"]
    files = [e["byte_source"] for e in media if e["type"] == "file"]
    # Each private chat has only one outstanding inbound turn. Image push packets have no provider reply ID.
    text_route = bool(texts) and all(e["request"] == "req-" + case.id and e["chat"] == chat for e in texts)
    right_stream = bool(finals) and len(finals) == 1 and len({e["stream"] for e in texts}) == 1
    media_route = all(e["chat"] == chat and finals and e["elapsed_ms"] >= finals[-1]["elapsed_ms"] for e in media)
    substantive = bool(usable) and not bool(PROVIDER_FAILURE.search(answer))
    history_owners = set(trace.get("history_senders", []))
    history_ok = history_owners <= {chat} and trace.get("history_received", False)
    checks = {
        "answer": bool(re.search(case.text, answer, re.DOTALL)) and (substantive or (case.blocked and case.id == "mcp-source-mismatch")),
        "source": not case.source or cited_docs == [case.source],
        "images": images == ([case.image] if case.image else []),
        "files": files == ([case.file] if case.file else []),
        "routing": text_route and right_stream and media_route,
        "private_history": history_ok,
        "clean_final": not bool(INTERNAL.search(answer)),
        "final_ack": len(finals) == 1,
    }
    if media and any(e["type"] == "image" for e in media):
        expected_hashes = [item["sha256"] for item in trace.get("mcp_images", [])]
        checks["mcp_to_wire_bytes"] = [e["sha256"] for e in media if e["type"] == "image"] == expected_hashes
    return {
        "id": case.id,
        "actor": case.actor,
        "inbound_type": "single",
        "inbound_request": "req-" + case.id,
        "chat": chat,
        "question": case.question,
        "switches": case.switches,
        "expected": {"media": requested, "text": case.text, "source": case.source, "blocked": case.blocked},
        "answer": answer,
        "stored_answer": stored_answer,
        "retrieved_documents": docs,
        "cited_documents": cited_docs,
        "checks": checks,
        "passed": all(checks.values()),
        "trace": trace,
        "media": media,
        "placeholder_ms": next((e["elapsed_ms"] for e in texts if e["text"] == PLACEHOLDER), None),
        "first_text_ms": usable[0]["elapsed_ms"] if usable else None,
        "first_substantive_ms": usable[0]["elapsed_ms"] if substantive else None,
        "final_ms": finals[-1]["elapsed_ms"] if finals else None,
        "stream_request_ids": sorted({e["request"] for e in texts}),
        "stream_ids": sorted({e["stream"] for e in texts}),
        "frame_count": len(texts),
    }


async def evaluate(stack, options, output):
    from aiohttp import web

    from api.channels.bootstrap import _make_chat_handler
    from api.channels.wecom import channel as wecom
    from api.db.services import hr_pi_service as pi
    from api.db.services.chat_channel_service import ChatChannelService
    from api.db.services.conversation_service import ConversationService
    from api.db.services.file2document_service import File2DocumentService
    from common import settings
    from mcp import ClientSession
    from test.evaluation.hr_pi.media_fixture import file_bytes, image_bytes
    from test.evaluation.hr_pi.media_gateway import LocalGateway
    from test.evaluation.hr_pi.replay import Model, ds, prepare, trace_calls
    from test.evaluation.hr_pi.snapshot import Retriever

    model = Model(os.environ["HR_PI_MODEL_BASE_URL"], os.environ["HR_PI_MODEL_API_KEY"], os.environ["HR_PI_MODEL"])
    dialog = prepare(stack, model)
    peer = LocalGateway(options.capture)
    app = web.Application()
    app.router.add_get("/", peer.connect)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    addr = str(runner.addresses[0][1])
    stack.enter_context(patch.object(wecom, "WECOM_WS_URL", "ws://127.0.0.1:" + addr + "/"))
    channel = wecom.WeComChannel(wecom.WeComAccount("sim-bot", connection_type="websocket", bot_id="local-virtual-bot", secret="synthetic"))
    cc = SimpleNamespace(chat_id=dialog.id, tenant_id=dialog.tenant_id)
    store = PrivateStore()

    def get_blob(bucket, fnm):
        if bucket == "sourcefiles":
            return file_bytes(fnm)
        assert bucket == "imagetemps"
        key = fnm.removesuffix(".png")
        if key == "missing":
            return None
        return image_bytes("stamp" if key == "swapped" else key)

    for obj, method, replacement in (
        (ConversationService, "get_or_create_for_channel", store.get),
        (ConversationService, "claim_channel_turn", store.claim),
        (ConversationService, "finish_channel_turn", store.finish),
        (ConversationService, "update_reference_evidence", store.evidence),
        (ConversationService, "release_channel_turn", lambda *_: None),
        (ChatChannelService, "get_by_id", lambda _: (True, cc)),
        (ds.DialogService, "get_by_id", lambda _: (True, dialog)),
        (settings, "STORAGE_IMPL", SimpleNamespace(get=get_blob)),
        (File2DocumentService, "get_storage_address", lambda doc_id: ("sourcefiles", doc_id)),
    ):
        stack.enter_context(patch.object(obj, method, replacement))
    stack.enter_context(patch.object(ds.settings, "retriever", Retriever(), create=True))
    stack.enter_context(patch.dict(os.environ, {"HR_PI_TENANT_ID": dialog.tenant_id, "HR_PI_DIALOG_ID": dialog.id, "HR_PI_ENABLED": "1"}))
    handler = _make_chat_handler(channel)
    finished = asyncio.Event()

    async def observe_turn(message):
        assert message.chat_type == "p2p" and message.chat_id == message.sender_id
        try:
            await handler(message)
        finally:
            finished.set()

    channel.set_message_handler(observe_turn)
    await channel.start()
    try:
        await asyncio.wait_for(peer.ready.wait(), 10)
        for sequence in SEQUENCES:
            store.records.clear()
            for case in sequence:
                if options.only and case.id not in options.only:
                    continue
                dlg, chan, quote, source = case.switches
                dialog.prompt_config.update(send_pdf_reference_images=dlg, quote=quote, send_source_file=source)
                channel.account.send_pdf_reference_images = chan
                trace = {"pi_attempts": 0, "tools": []}
                finished.clear()
                original = pi.decide

                async def observe_history(messages, question, history, datasets, *, trace=trace, original=original):
                    trace.update(
                        history_received=True,
                        history_senders=sorted({m["sender_id"] for m in messages if "sender_id" in m}),
                        history_size=len(messages) - 1,
                        history_docs=[c["document_id"] for c in history.chunks],
                    )
                    return await original(messages, question, history, datasets)

                original_tool = ClientSession.call_tool

                async def observe_payload(session, name, arguments=None, *, original_tool=original_tool, trace=trace, **kwargs):
                    result = await original_tool(session, name, arguments, **kwargs)
                    if name == "get_chunk_image" and not result.isError:
                        meta = json.loads(result.content[0].text)
                        for block in result.content:
                            if block.type == "image":
                                data = base64.b64decode(block.data, validate=True)
                                trace.setdefault("mcp_images", []).append({"source": meta, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
                    return result

                with patch.object(pi, "decide", observe_history), patch.object(ClientSession, "call_tool", observe_payload), trace_calls("pi", trace):
                    await peer.incoming(case)
                    await asyncio.wait_for(finished.wait(), 45)
                row = score(case, peer, store, trace)
                print(json.dumps(row, ensure_ascii=False), file=output, flush=True)
                print(case.id, row["passed"], row["first_text_ms"], file=sys.stderr, flush=True)
    finally:
        await channel.stop()
        await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--only", action="append")
    parser.add_argument("--capture", type=Path, help="New directory to retain the reassembled bytes pushed to the simulated client")
    parser.add_argument("--node", default=shutil.which("node"))
    args = parser.parse_args()
    required = ("HR_PI_MODEL", "HR_PI_MODEL_BASE_URL", "HR_PI_MODEL_API_KEY")
    if not all(os.environ.get(k) for k in required):
        parser.error("Pass the configured test model settings through the environment")
    if args.capture:
        args.capture.mkdir()
    with ExitStack() as stack:
        output = stack.enter_context(args.output.open("x", encoding="utf-8"))
        fixture, sidecar = port(), port()
        while fixture == sidecar:
            sidecar = port()
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "HR_PI_SECRET": secrets.token_urlsafe(32),
                    "HR_PI_PORT": str(sidecar),
                    "HR_PI_URL": f"http://127.0.0.1:{sidecar}",
                    "HR_PI_MCP_URL": f"http://127.0.0.1:{fixture}/mcp",
                    "HR_PI_MCP_TOKEN": "synthetic",
                    "HR_PI_TIMEOUT_SECONDS": "6",
                    "HR_PI_EVAL_PORT": str(fixture),
                    "NODE_USE_ENV_PROXY": "1",
                    "HF_HUB_OFFLINE": "1",
                    "POLARS_SKIP_CPU_CHECK": "1",
                },
            )
        )
        local = {k: v for k, v in os.environ.items() if k not in {"HR_PI_SECRET", "HR_PI_MODEL_API_KEY"}}
        start(stack, [sys.executable, "-m", "test.evaluation.hr_pi.media_fixture"], local, fixture)
        start(stack, [args.node, "agent/hr_pi/server.mjs"], os.environ.copy(), sidecar)
        asyncio.run(evaluate(stack, args, output))


if __name__ == "__main__":
    main()
