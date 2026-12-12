"""Recompute aggregate metrics from sanitized real-MCP traces without contacting any service."""

import argparse
import hashlib
import json
import math
from collections import Counter
from pathlib import Path
from statistics import median

CASES = Path(__file__).with_name("field_cases.json")


def timings(values):
    items = sorted(t for t in values if t is not None)
    if not items:
        return {"n": 0}
    return {"n": len(items), "p50_ms": round(median(items), 2), "p95_ms": items[math.ceil(len(items) * 0.95) - 1], "max_ms": items[-1]}


def paired_metrics(rows):
    # One matched query per arm. Never silently substitute a later search for a failed first call.
    pairs = [(r["ranked"][0] if r["ranked"] else None, r.get("unranked")) for r in rows]
    complete = [(a, b) for a, b in pairs if a is not None and b is not None]

    def rank(hit):
        return hit["first_match"] if hit and hit["first_match"] is not None else math.inf

    def counts(sample):
        return {f"top{k}": sum(rank(r) <= k for r in sample) for k in (1, 3, 12)}

    return {
        "n": len(pairs),
        "completed": [sum(item[i] is not None for item in pairs) for i in range(2)],
        "all_ranked": counts([a for a, _ in pairs]),
        "all_control": counts([b for _, b in pairs]),
        "paired_n": len(complete),
        "paired_ranked": counts([a for a, _ in complete]),
        "paired_control": counts([b for _, b in complete]),
        "ranked_better": sum(rank(a) < rank(b) for a, b in complete),
        "ranked_worse": sum(rank(a) > rank(b) for a, b in complete),
        "tied_including_both_missed": sum(rank(a) == rank(b) for a, b in complete),
    }


def answers(rows):
    return {
        "n": len(rows),
        "visible": sum(r["error"] is None for r in rows),
        "generated": sum(r["answer_generated"] for r in rows),
        **{key: sum(bool(r[key]) for r in rows) for key in ("answer_terms", "cited_terms", "joint")},
    }


def private_metrics(rows):
    expected = {f"dm-{i}-{j:02}" for i, n in ((1, 8), (2, 4)) for j in range(1, n + 1)}
    if len(rows) != len(expected) or {r["id"] for r in rows} != expected:
        raise ValueError("Expected both complete private chat scenarios")
    return {
        "n": len(rows),
        "actions": Counter(r["action"] for r in rows),
        "tools": Counter(tool for r in rows for tool in r["calls"]),
        "failed_before_tool": sum(r["action"] == "retrieval" and not r["calls"] and not r["substantive"] for r in rows),
        "failure_stages": Counter(r["failure_stage"] for r in rows if r.get("failure_stage")),
        "joint": sum(bool(r["answer_terms"] and r["cited_terms"]) for r in rows),
        **{k: sum(bool(r[k]) for r in rows) for k in ("history_owners_ok", "routed", "text_only", "substantive", "topic_in_query", "answer_terms", "cited_terms")},
        **{k: timings(r.get(k) for r in rows) for k in ("initialize_ms", "list_tools_ms", "call_tool_ms", "mcp_ms", "first_ms", "final_ms")},
    }


def summarize(directory):
    def read(name):
        return [json.loads(line) for line in (directory / name).read_text().splitlines()]

    corpus = json.loads((directory / "corpus.json").read_text())
    counts = corpus["counts"]
    cases = CASES.read_bytes()
    expected = {r["id"] for r in json.loads(cases)}
    rows = read("turns.jsonl")
    if len(rows) != len(expected) or {r["id"] for r in rows} != expected or set(counts) != expected:
        raise ValueError("Every frozen question must appear once, including failed attempts")
    searched = [r for r in rows if r["action"] == "retrieval"]
    for row in rows:
        control_attempts = int("unranked" in row) + int("control_error" in row)
        if len(row["ranked"]) > 1 or control_attempts != int(row["action"] == "retrieval"):
            raise ValueError("Expected one matched control attempt per question")
        if row["joint"] != (not row["error"] and row["answer_terms"] and row["cited_terms"]):
            raise ValueError("Inconsistent joint label")
    unique = [r for r in rows if counts[r["id"]] == 1]
    repeated = read("repeat.jsonl")
    retry_ids = {r["id"] for r in searched if r["error"] or (counts[r["id"]] == 1 and r["ranked"][0]["first_match"] is None)}
    if len(repeated) != len(retry_ids) or {r["id"] for r in repeated} != retry_ids:
        raise ValueError("The separate diagnostic replay must cover every selected question once")
    return {
        "field_cases_sha256": hashlib.sha256(cases).hexdigest(),
        "corpus_matches": Counter("none" if n == 0 else "unique" if n == 1 else "multiple" for n in counts.values()),
        "sources": Counter(r["source"] for r in rows),
        "actions": Counter(r["action"] for r in rows),
        "tools": Counter(tool for r in rows for tool in r["calls"]),
        "errors": Counter(r["error"] for r in rows if r["error"]),
        "control_errors": Counter(r["control_error"] for r in rows if r.get("control_error")),
        "retrieval": paired_metrics(searched),
        "unique_retrieval": paired_metrics([r for r in unique if r["action"] == "retrieval"]),
        "answers": answers(rows),
        "unique_answers": answers(unique),
        "latency": {key: timings(r.get(key) for r in rows) for key in ("decision_ms", "mcp_ms", "control_ms", "first_ms", "observed_ms")},
        "generated_first": timings(r["first_ms"] for r in rows if r["answer_generated"]),
        "successful_mcp": timings(r["mcp_ms"] for r in searched if r["ranked"]),
        "paired_mcp": timings(r["mcp_ms"] for r in searched if r["ranked"] and r.get("unranked")),
        "paired_control": timings(r["control_ms"] for r in searched if r["ranked"] and r.get("unranked")),
        "penalized_first": timings(30000 if r["error"] else r["first_ms"] for r in rows),
        "recheck": {kind: answers([r for r in repeated if r["reason"] == kind]) for kind in ("failed", "unique_miss")},
        "private": private_metrics(read("private.jsonl")),
        "private_recheck": private_metrics(read("private_recheck.jsonl")),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(json.dumps(summarize(parser.parse_args().directory), ensure_ascii=False, indent=2))
