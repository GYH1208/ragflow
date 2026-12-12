"""Compare paired HR Pi replays using sanitized, per-question observations."""

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import median

from test.evaluation.hr_pi.real_mcp_summary import CASES, private_metrics, timings


def comparison(rows):
    report = {"n": len(rows)}
    for arm in ("before", "after"):
        turns = [r[arm] for r in rows]
        report[arm] = {
            "outcomes": Counter(r["status"] for r in turns),
            "answer_terms": sum(r["answer_terms"] for r in turns),
            "cited_terms": sum(r["cited_terms"] for r in turns),
            "joint": sum(r["joint"] for r in turns),
            "first": timings(r["first_ms"] for r in turns),
            "tool_calls": sum(r["tool_calls"] for r in turns),
            "reviewed_turns": sum(bool(r["reviews"]) for r in turns),
            "reviews": sum(len(r["reviews"]) for r in turns),
        }
    differences = [r["after"]["first_ms"] - r["before"]["first_ms"] for r in rows if r["before"]["first_ms"] is not None and r["after"]["first_ms"] is not None]
    report["paired_difference_median_ms"] = round(median(differences), 2) if differences else None
    return report


def answer_timings(turns):
    # First text also includes prompt assembly, streaming buffers and local processing.
    eligible = [r for r in turns if r["status"] == "answer" and all(r[k] is not None for k in ("decision_ms", "fetch_ms", "first_ms"))]
    return {
        "decision": timings(r["decision_ms"] for r in eligible),
        "fetch_including_review": timings(r["fetch_ms"] for r in eligible),
        "other_until_first": timings(round(r["first_ms"] - r["decision_ms"] - r["fetch_ms"], 2) for r in eligible),
        "first": timings(r["first_ms"] for r in eligible),
    }


def summarize(directory):
    def read(file):
        return [json.loads(line) for line in (directory / file).read_text().splitlines()]

    pairs = read("pairs.jsonl")
    expected = {r["id"] for r in json.loads(CASES.read_text())}
    if len(pairs) != len(expected) or {r["id"] for r in pairs} != expected:
        raise ValueError("Require every frozen case exactly once")
    forced = read("injected.jsonl")
    if len(forced) != 9 or len({r["id"] for r in forced}) != 9 or not all(r["id"] in expected for r in forced):
        raise ValueError("Keep the nine injected cases separate from the natural replay")
    for r in [*forced, *(p[key] for p in pairs for key in ("before", "broad", "after"))]:
        if not 0 <= r["tool_calls"] <= 3 or r["tool_calls"] != len(r["reranked"]) or len(r["reviews"]) != len(r["review_ms"]):
            raise ValueError("Invalid tool or review counts")
        if r["joint"] != (r["status"] == "answer" and r["answer_terms"] and r["cited_terms"]):
            raise ValueError("Inconsistent term labels")
    return {
        "all": comparison(pairs),
        "answer_timings": {k: answer_timings(p[k] for p in pairs) for k in ("before", "broad", "after")},
        "broad_to_final": comparison([{"before": p["broad"], "after": p["after"]} for p in pairs]),
        "skipped_review": comparison([{"before": p["broad"], "after": p["after"]} for p in pairs if p["broad"]["reviews"] and not p["after"]["reviews"]]),
        "single_search": comparison([p for p in pairs if p["after"]["tool_calls"] == 1 and not p["after"]["reviews"]]),
        "review_no_retry": comparison([p for p in pairs if p["after"]["tool_calls"] == 1 and p["after"]["reviews"]]),
        "multiple_tools": comparison([p for p in pairs if p["after"]["tool_calls"] > 1]),
        "no_tools": comparison([p for p in pairs if p["after"]["tool_calls"] == 0]),
        "review_latency": timings(time for r in pairs for time in r["after"]["review_ms"]),
        "gained": [p["id"] for p in pairs if p["after"]["joint"] and not p["before"]["joint"]],
        "lost": [p["id"] for p in pairs if p["before"]["joint"] and not p["after"]["joint"]],
        "injected": {
            "n": len(forced),
            "retried": sum(r["tool_calls"] > 1 for r in forced),
            "joint": sum(r["joint"] for r in forced),
            "outcomes": Counter(r["status"] for r in forced),
        },
        "private_broad": private_metrics(read("private-broad.jsonl")),
        "private": private_metrics(read("private.jsonl")),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(json.dumps(summarize(parser.parse_args().directory), ensure_ascii=False, indent=2))
