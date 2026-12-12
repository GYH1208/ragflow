"""Launch isolated test servers, run paired chat streams, and tear down the servers."""

import argparse
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start(stack, command, env, listen_port, *, startup_timeout=15):
    proc = subprocess.Popen(command, env=env, cwd=ROOT)

    def stop():
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    stack.callback(stop)
    until = time.monotonic() + startup_timeout
    while time.monotonic() < until:
        if proc.poll() is not None:
            raise RuntimeError(f"Local fixture process exited ({proc.returncode})")
        try:
            with socket.create_connection(("127.0.0.1", listen_port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("Local fixture server did not start")


def check_fixture(path):
    # Check the transport contract separately from the canned provider's language quality.
    with path.open() as handle:
        for line in handle:
            row = json.loads(line)
            if row["error"]:
                raise RuntimeError(f"Fixture turn did not deliver: {row['id']}")
            if row["arm"] == "baseline":
                continue
            trace = row["trace"]
            if trace["pi_attempts"] != 1 or "action" not in trace or row["python_retrievals"] != 0:
                raise RuntimeError(f"Fixture turn bypassed Pi/MCP: {row['id']}")
            expected_tools = {
                "card-faq": ["ragflow_retrieval"],
                "file-faq": ["ragflow_retrieval"],
                "ambiguous": [],
                "group-new-speaker": [],
                "named-doc": ["search_documents", "get_document_chunks"],
                "ambiguous-doc": ["search_documents"],
            }
            if row["id"] in expected_tools and (not row["correct"] or trace["tools"] != expected_tools[row["id"]]):
                raise RuntimeError(f"Unexpected fixture result: {row['id']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("fixture", "configured"), default="fixture")
    parser.add_argument("--node", default=shutil.which("node") or "node")
    parser.add_argument("--arm", choices=("baseline", "pi", "both"))
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--suite", choices=("regression", "holdout", "concurrent"), default="regression")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    args.arm = args.arm or ("pi" if args.suite == "concurrent" else "both")
    if args.suite == "concurrent" and (args.arm != "pi" or args.repeats != 1 or args.case):
        parser.error("The concurrent suite runs its two fixed four-user batches through Pi")
    if args.repeats < 1 or Path(args.output).exists():
        parser.error("Choose a new output file and at least one repeat")
    fixture_port, node_port = port(), port()
    while node_port == fixture_port:
        node_port = port()
    fixture_url = f"http://127.0.0.1:{fixture_port}"
    env = {
        **os.environ,
        "HR_PI_SECRET": secrets.token_urlsafe(32),
        "HR_PI_PORT": str(node_port),
        "HR_PI_URL": f"http://127.0.0.1:{node_port}",
        "HR_PI_MCP_URL": fixture_url + "/mcp",
        "HR_PI_MCP_TOKEN": "synthetic-mcp",
        "HR_PI_TIMEOUT_SECONDS": "6",
        "HR_PI_EVAL_PORT": str(fixture_port),
        "NODE_USE_ENV_PROXY": "1",
        "HF_HUB_OFFLINE": "1",
        "POLARS_SKIP_CPU_CHECK": "1",
    }
    if args.provider == "fixture":
        env.update(HR_PI_MODEL="qwen-synthetic", HR_PI_MODEL_API_KEY="synthetic", HR_PI_MODEL_BASE_URL=fixture_url + "/v1")
    elif not all(env.get(k) for k in ("HR_PI_MODEL", "HR_PI_MODEL_BASE_URL", "HR_PI_MODEL_API_KEY")):
        parser.error("Provide all three model settings for the configured provider")
    with ExitStack() as stack:
        local_env = {k: v for k, v in env.items() if k not in {"HR_PI_SECRET", "HR_PI_MODEL_API_KEY"}}
        start(stack, [sys.executable, "-m", "test.evaluation.hr_pi.fixtures"], local_env, fixture_port)
        if args.arm != "baseline":
            start(stack, [args.node, "agent/hr_pi/server.mjs"], env, node_port)
        if args.suite == "concurrent":
            command = [sys.executable, "-m", "test.evaluation.hr_pi.concurrent", "--output", str(Path(args.output).resolve())]
            return subprocess.run(command, cwd=ROOT, env=env, check=False).returncode
        command = [sys.executable, "-m", "test.evaluation.hr_pi.replay", "--arm", args.arm, "--repeats", str(args.repeats), "--output", str(Path(args.output).resolve())]
        command += ["--suite", args.suite]
        for key in args.case:
            command += ["--case", key]
        code = subprocess.run(command, cwd=ROOT, env=env, check=False).returncode
        if code == 0 and args.provider == "fixture":
            check_fixture(Path(args.output))
        return code


if __name__ == "__main__":
    sys.exit(main())
