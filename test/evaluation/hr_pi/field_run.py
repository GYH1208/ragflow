"""Run the two real dialog streams against an isolated, anonymous FAQ index."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from test.evaluation.hr_pi import field_index
from test.evaluation.hr_pi.run import ROOT, port, start


def grade(case, answer, refs):
    from test.evaluation.hr_pi.replay import CITATION

    chunks = refs.get("chunks", [])
    indices = [int(i) for i in CITATION.findall(answer)]
    evidence = [chunks[i].get("chunk_id") if i < len(chunks) else None for i in indices]
    rendered = CITATION.sub("", answer).replace(" ", "")
    facts = all(re.search(pattern, rendered, re.IGNORECASE) for pattern in case["require"])
    cited = bool(evidence) and set(evidence) == {case["chunk"]}
    return {"fact_match": facts, "citation_match": cited, "cited_chunks": evidence}


async def worker(offset, shards, output):
    from test.evaluation.hr_pi import replay

    os.environ.update(HR_PI_TENANT_ID="tenant-synthetic", HR_PI_DIALOG_ID="dialog-synthetic")
    model = replay.Model(os.environ["HR_PI_MODEL_BASE_URL"], os.environ["HR_PI_MODEL_API_KEY"], os.environ["HR_PI_MODEL"])
    digest = hashlib.sha256((field_index.HERE / "field_cases.json").read_bytes()).hexdigest()
    with ExitStack() as stack, output.open("x", encoding="utf-8") as f:
        dialog = replay.prepare(stack, model)
        stack.enter_context(patch.object(replay, "Retriever", field_index.Retriever))
        for i, case in enumerate(field_index.CASES):
            if i % shards != offset:
                continue
            # Alternate order in each independent worker; each arm gets a new employee session.
            arms = ["pi", "baseline"] if (i // shards + offset) % 2 else ["baseline", "pi"]
            for arm in arms:
                observed = {"fact_match": False, "citation_match": False, "cited_chunks": []}

                def check(case, answer, refs, *, observed=observed):
                    observed.update(grade(case, answer, refs))
                    return observed["fact_match"] and observed["citation_match"]

                with patch.object(replay, "check", check):
                    result = await replay.measure(case, arm, model, dialog, 0, session_id=f"field-synthetic-{arm}-{i}")
                # Model application traces may contain freeform text, retain only allowlisted structured fields.
                trace = result["trace"]
                result["trace"] = {k: trace[k] for k in ("pi_attempts", "tools", "action", "pi_error", "pi_http_status") if k in trace}
                if result["error"]:
                    result["answer"] = ""
                result.update(observed, corpus_sha256=digest, source=case["source"])
                print(json.dumps(result, ensure_ascii=False), file=f, flush=True)


def launch(args):
    if args.shards <= 0 or args.output.exists() or not args.output.parent.is_dir():
        raise ValueError("Choose a new output file and a positive worker count")
    parts = [args.output.with_name(f"{args.output.name}.part-{i}") for i in range(args.shards)]
    if any(p.exists() for p in parts):
        raise ValueError("Existing partial outputs require a separate output name")
    fixture_port, node_port = port(), port()
    while node_port == fixture_port:
        node_port = port()
    env = dict(
        os.environ,
        HR_PI_SECRET=secrets.token_urlsafe(32),
        HR_PI_PORT=str(node_port),
        HR_PI_URL=f"http://127.0.0.1:{node_port}",
        HR_PI_MCP_URL=f"http://127.0.0.1:{fixture_port}/mcp",
        HR_PI_MCP_TOKEN="synthetic-field",
        HR_PI_EVAL_PORT=str(fixture_port),
        HR_PI_TIMEOUT_SECONDS="6",
        NODE_USE_ENV_PROXY="1",
        HF_HUB_OFFLINE="1",
        POLARS_SKIP_CPU_CHECK="1",
    )
    if not all(env.get(k) for k in ("HR_PI_MODEL", "HR_PI_MODEL_BASE_URL", "HR_PI_MODEL_API_KEY")):
        raise ValueError("Configure the three model settings for the offline replay")
    with ExitStack() as stack:
        local_env = {k: v for k, v in env.items() if k not in {"HR_PI_SECRET", "HR_PI_MODEL_API_KEY"}}
        start(stack, [sys.executable, "-m", "test.evaluation.hr_pi.field_fixture"], local_env, fixture_port)
        start(stack, [args.node, "agent/hr_pi/server.mjs"], env, node_port)
        procs = []
        for i, part in enumerate(parts):
            proc = subprocess.Popen([sys.executable, "-m", "test.evaluation.hr_pi.field_run", "--worker", str(i), "--shards", str(args.shards), "--output", str(part)], cwd=ROOT, env=env)
            stack.callback(proc.terminate)
            procs.append(proc)
        if any(code != 0 for code in [p.wait() for p in procs]):
            raise RuntimeError("A field replay worker failed; partial outputs have been retained")
    records = [json.loads(line) for p in parts for line in p.read_text().splitlines()]
    expected = {(c["id"], a) for c in field_index.CASES for a in ["pi", "baseline"]}
    if len(records) != len(expected) or {(r["id"], r["arm"]) for r in records} != expected:
        raise RuntimeError("Incomplete paired output")
    with args.output.open("x") as out:
        for r in sorted(records, key=lambda r: (r["id"], r["arm"])):
            print(json.dumps(r, ensure_ascii=False), file=out)
    for p in parts:
        p.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=int)
    parser.add_argument("--shards", type=int, default=1)
    parser.add_argument("--node", default="node")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.worker is None:
        launch(args)
    else:
        asyncio.run(worker(args.worker, args.shards, args.output))
