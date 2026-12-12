"""Paired synthetic one-to-one WeCom conversations with separate state per employee and arm."""

import argparse
import asyncio
import copy
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from test.evaluation.hr_pi import run, snapshot

HERE = Path(__file__).parent
FROZEN = HERE / "dialogues_cases.json"
CASE_SHA256 = "153a34b8fb1ece72091e71c277c4600f1e2a928644b6141672bf3f0b78a49cc4"
INPUTS = json.loads(FROZEN.read_text())
RETURN_CASES = HERE / "return_cases.json"
RETURN_SHA256 = "2128bf534f7dcf75985c2164ad25b7c71a67adb460a07974e4770e7c64b0a715"
MODULE = "test.evaluation.hr_pi.dialogues"
CITATION = re.compile(r"\[(?:ID:)?(\d+)\]")
ASK = re.compile(r"[?？]|请.{0,8}(提供|告知|补充|确认|说明|明确|选择|指出|告诉|描述)")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(suite="original"):
    assert digest(FROZEN) == CASE_SHA256
    if suite == "return":
        assert digest(RETURN_CASES) == RETURN_SHA256
        scripts = json.loads(RETURN_CASES.read_text())
        assert len({s["id"] for s in scripts}) == len(scripts) == 8
        valid = {row[0] for row in INPUTS["corpus"]}
        for script in scripts:
            turns = script["turns"]
            assert len(turns) == 5 and {t["actor"] for t in turns} == {"employee-a"}
            a, b = turns[0]["source"], turns[2]["source"]
            assert a != b and {a, b} <= valid and [t["source"] for t in turns] == [a, a, b, b, a]
            assert all(t["require"] for t in turns)
        return scripts, RETURN_SHA256
    assert suite == "original"
    scripts = INPUTS["scripts"]
    assert len({s["id"] for s in scripts}) == len(scripts) == 64
    assert len({s["turns"][0]["question"] for s in scripts}) == 64
    assert sum(len(s["turns"]) for s in scripts) == 160
    assert len({s["topic"] for s in scripts}) == 16
    for script in scripts:
        turns = script["turns"]
        assert len(turns) in (2, 4)
        if len(turns) == 4:
            assert [t["actor"] for t in turns] == ["employee-a", "employee-b"] * 2
        for t in turns:
            assert ("source" in t and t["require"]) or t["clarify"]
    return scripts, CASE_SHA256


def install_corpus():
    # fixtures imports a reference to CORPUS; mutation before import keeps both transports identical.
    snapshot.CORPUS[:] = INPUTS["corpus"]


def scoring(turn, answer, raw_ref):
    text = CITATION.sub("", answer)
    chunks = raw_ref.get("chunks") or []
    markers = [int(n) for n in CITATION.findall(answer)]
    cited = [chunks[i].get("chunk_id", chunks[i].get("id")) if i < len(chunks) else "invalid-index" for i in markers]
    forbidden = [p for p in turn["forbid"] if re.search(p, text)]
    if "clarify" in turn:
        specific = bool(ASK.search(text) and re.search(turn["clarify"], text))
        result = {"specific_clarification": specific, "cited": cited, "forbidden": forbidden}
        return specific and not forbidden, result
    missing = [p for p in turn["require"] if not re.search(p, text)]
    refs_match = set(cited) == {turn["source"]}
    return not (missing or forbidden) and refs_match, {"missing": missing, "forbidden": forbidden, "cited": cited, "expected_citation": turn["source"]}


async def worker(args):
    from api.channels.bootstrap import _select_channel_history
    from api.db.services import hr_pi_service
    from api.db.services.conversation_service import structure_answer
    from test.evaluation.hr_pi import replay

    scripts, case_sha = verify(args.suite)
    install_corpus()
    os.environ.update(HR_PI_TENANT_ID="tenant-synthetic", HR_PI_DIALOG_ID="dialog-synthetic")
    model = replay.Model(os.environ["HR_PI_MODEL_BASE_URL"], os.environ["HR_PI_MODEL_API_KEY"], os.environ["HR_PI_MODEL"])
    with ExitStack() as stack:
        dialog = replay.prepare(stack, model)
        output = stack.enter_context(args.output.open("x", encoding="utf-8"))
        for index, script in enumerate(scripts):
            if index % args.workers != args.shard:
                continue
            arms = ["baseline", "pi"] if index % 2 == 0 else ["pi", "baseline"]
            for arm in ["pi"] if args.pi_only else arms:
                states = {}
                for step, turn in enumerate(script["turns"], 1):
                    actor = turn["actor"]
                    # No shared channel transcript: a private contact is the WeCom destination.
                    dest = f"dm-{script['id']}-{actor}"
                    session = f"session-{arm}-{dest}"
                    state = states.setdefault(dest, {"messages": [], "references": []})
                    mid = f"{session}-{step}"
                    # All turns have fresh, increasing timestamps in the same active session.
                    state["messages"].append({"id": mid, "role": "user", "sender_id": actor, "content": turn["question"], "created_at": time.time()})
                    messages = hr_pi_service.actor_messages(state["messages"], actor)
                    selected = _select_channel_history(messages, refine_multiturn=True)
                    prior = hr_pi_service.PiHistory.from_conversation(selected, state["references"])
                    captured = {}
                    real_chat = replay.ds.async_chat

                    async def observed_chat(*a, arm=arm, prior=prior, real_chat=real_chat, captured=captured, **kw):
                        if arm == "pi":
                            kw["_pi_history"] = prior
                        async for event in real_chat(*a, **kw):
                            if event.get("final"):
                                captured.update(copy.deepcopy(event.get("reference") or {}))
                            yield event

                    case = {"id": script["id"], "group": script["group"], **turn}
                    # measure() owns timing and the real Pi/rewrite instrumentation. Our rubric
                    # scores both arms independently from the captured final citations below.
                    with patch.object(replay.ds, "async_chat", observed_chat), patch.object(replay, "check", lambda *a: True):
                        started = time.time()
                        row = await replay.measure(case, arm, model, dialog, 0, messages=selected, session_id=session)
                        finished = time.time()
                    correct, detail = scoring(turn, row["answer"], captured)
                    row.update(
                        turn=step,
                        topic=script["topic"],
                        subtype=script["subtype"],
                        actor=actor,
                        destination=dest,
                        session=session,
                        chat_type="private",
                        question=turn["question"],
                        gold=turn,
                        history_ids=[m["id"] for m in selected[:-1]],
                        history_assistant_sha256=[hashlib.sha256(m["content"].encode()).hexdigest() for m in selected[:-1] if m["role"] == "assistant"],
                        prior_sources=[r["id"] for r in prior.chunks],
                        grading=detail,
                        correct=bool(correct and not row["error"]),
                        started=started,
                        finished=finished,
                        shard=args.shard,
                        case_sha256=case_sha,
                        model=os.environ["HR_PI_MODEL"],
                    )
                    if captured:
                        reference = structure_answer(None, {"answer": row["answer"], "final": True, "reference": captured}, mid, session)["reference"]
                    else:
                        reference = {"message_id": mid, "chunks": []}
                    row["reference_chunks"] = [{"id": c["id"], "document_id": c["document_id"], "name": c["document_name"]} for c in reference["chunks"]]
                    if row["answer"]:
                        state["messages"].append({"id": mid, "role": "assistant", "sender_id": actor, "content": row["answer"], "created_at": time.time()})
                        state["references"].append(reference)
                    print(json.dumps(row, ensure_ascii=False), file=output, flush=True)
                    print(script["id"], step, arm, row["correct"], row["error"], flush=True)


def launch(args):
    _, case_sha = verify(args.suite)
    base = os.environ["HR_PI_MODEL_BASE_URL"]
    assert urlsplit(base).scheme == "https" and os.environ["HR_PI_MODEL_API_KEY"]
    out = args.output.resolve()
    out.mkdir(exist_ok=False, parents=True)
    mcp_port, pi_port = run.port(), run.port()
    while mcp_port == pi_port:
        pi_port = run.port()
    env = dict(
        os.environ,
        HR_PI_SECRET=secrets.token_urlsafe(32),
        HR_PI_PORT=str(pi_port),
        HR_PI_URL=f"http://127.0.0.1:{pi_port}",
        HR_PI_MCP_URL=f"http://127.0.0.1:{mcp_port}/mcp",
        HR_PI_MCP_TOKEN="synthetic-mcp",
        HR_PI_EVAL_PORT=str(mcp_port),
        HR_PI_TIMEOUT_SECONDS="6",
        NODE_USE_ENV_PROXY="1",
        HF_HUB_OFFLINE="1",
        POLARS_SKIP_CPU_CHECK="1",
    )
    versions = {
        p: digest(run.ROOT / p)
        for p in (
            "api/channels/bootstrap.py",
            "api/db/services/hr_pi_service.py",
            "api/db/services/hr_pi_tools.py",
            "api/db/services/dialog_service.py",
            "agent/hr_pi/server.mjs",
            "agent/hr_pi/protocol.mjs",
            "rag/prompts/hr_pi_personal_qa.md",
            "test/evaluation/hr_pi/dialogues.py",
            "test/evaluation/hr_pi/replay.py",
            "test/evaluation/hr_pi/fixtures.py",
            "test/evaluation/hr_pi/snapshot.py",
        )
    }
    meta = {
        "suite": args.suite,
        "pi_only": args.pi_only,
        "case_sha256": case_sha,
        "corpus_file_sha256": CASE_SHA256,
        "source_sha256_at_launch": versions,
        "workers": args.workers,
        "model": env["HR_PI_MODEL"],
        "model_host": urlsplit(base).hostname,
        "model_path": urlsplit(base).path,
        "pi_endpoint": env["HR_PI_URL"],
        "mcp_endpoint": env["HR_PI_MCP_URL"],
        "started": time.time(),
    }
    (out / "run.json").write_text(json.dumps(meta, indent=2) + "\n")
    with ExitStack() as stack:
        fixtures_env = {k: v for k, v in env.items() if k not in ("HR_PI_SECRET", "HR_PI_MODEL_API_KEY")}
        run.start(stack, [sys.executable, "-m", MODULE, "fixture"], fixtures_env, mcp_port)
        run.start(stack, [args.node, "agent/hr_pi/server.mjs"], env, pi_port)
        children = []
        for i in range(args.workers):
            cmd = [sys.executable, "-m", MODULE, "worker", "--workers", str(args.workers), "--shard", str(i), "--output", str(out / f"shard-{i}.jsonl")]
            cmd.extend(["--suite", args.suite])
            if args.pi_only:
                cmd.append("--pi-only")
            child = subprocess.Popen(cmd, env=env, cwd=run.ROOT)
            children.append(child)
            stack.callback(lambda p=child: p.terminate() if p.poll() is None else None)
        status = [p.wait() for p in children]
    meta.update(finished=time.time(), exit_codes=status)
    (out / "run.json").write_text(json.dumps(meta, indent=2) + "\n")
    if any(status):
        raise SystemExit(f"worker failure {status}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=("verify", "fixture", "worker", "launch"))
    ap.add_argument("--workers", type=int, default=3, choices=range(1, 5))
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--suite", choices=("original", "return"), default="original")
    ap.add_argument("--pi-only", action="store_true", help="Compare against a separately recorded matching baseline in dialogues_summary")
    ap.add_argument("--node", default="node")
    ap.add_argument("--output", type=Path)
    args = ap.parse_args()
    if args.action == "verify":
        verify(args.suite)
    elif args.action == "fixture":
        verify()
        install_corpus()
        from test.evaluation.hr_pi.fixtures import mcp

        mcp.run(transport="streamable-http")
    elif args.action == "worker":
        asyncio.run(worker(args))
    elif args.action == "launch":
        launch(args)
