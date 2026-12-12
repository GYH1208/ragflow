"""Summarize paired output. Percentiles use nearest rank; bootstrap clusters by case."""

import argparse
import json
import math
import random
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean


def percentile(values, p=0.95):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


def pair_rows(rows):
    pairs = defaultdict(dict)
    for row in rows:
        key = row["id"], row["repeat"]
        if row["arm"] in pairs[key]:
            raise ValueError(f"Duplicate arm in pair {key}")
        pairs[key][row["arm"]] = row
    if not pairs or any(p.keys() != {"baseline", "pi"} for p in pairs.values()):
        raise ValueError("Incomplete paired replay")
    return list(pairs.values())


def summarize(rows):
    all_pairs = pair_rows(rows)
    labels = {c["id"]: c for name in ("cases.json", "holdout.json") for c in json.loads(Path(__file__).with_name(name).read_text())}
    result = {"overall": {}}
    for arm in ("baseline", "pi"):
        turns = [p[arm] for p in all_pairs]
        answerable = [r for r in turns if "chunk" in labels[r["id"]]]
        result["overall"][arm] = {
            "correct": sum(r["correct"] for r in turns),
            "n": len(turns),
            "undelivered": sum(bool(r["error"]) for r in turns),
            "decision_clarifications_on_answerable": sum("clarify" in (r["trace"].get("action"), r["trace"].get("rewrite_action")) for r in answerable),
            "answerable": len(answerable),
            "pi_attempts": sum(r["trace"]["pi_attempts"] for r in turns),
            "pi_decision_errors": sum("pi_error" in r["trace"] for r in turns),
            "python_model_calls": Counter(c for r in turns for c in r["python_calls"]),
            "mcp_calls": Counter(c for r in turns for c in r["trace"]["tools"]),
            "python_retrievals": sum(r["python_retrievals"] for r in turns),
        }
    for group in ("fast", "complex"):
        pairs = [p for p in all_pairs if p["baseline"]["group"] == group]
        if not pairs:
            continue
        metrics = {}
        for arm in ("baseline", "pi"):
            turns = [p[arm] for p in pairs]
            metrics[arm] = {"correct": sum(r["correct"] for r in turns), "n": len(turns), "undelivered": sum(bool(r["error"]) for r in turns)}
            for field in ("first_ms", "total_ms"):
                metrics[arm][field] = {str(p): percentile([r[field] for r in turns], p) for p in (0.5, 0.95)}

        def effects(sample):
            return [
                100 * mean(int(p["pi"]["correct"]) - int(p["baseline"]["correct"]) for p in sample),
                percentile([p["pi"]["first_ms"] - p["baseline"]["first_ms"] for p in sample]),
                percentile([p["pi"]["first_ms"] for p in sample]) / percentile([p["baseline"]["first_ms"] for p in sample]),
            ]

        by_case = defaultdict(list)
        for p in pairs:
            by_case[p["baseline"]["id"]].append(p)
        keys = list(by_case)
        rng = random.Random(20261212)
        draws = []
        for _ in range(4000):
            sampled_keys = rng.choices(keys, k=len(keys))
            draws.append(effects([p for key in sampled_keys for p in by_case[key]]))
        for key, value, column in zip(("quality_difference_pp", "paired_first_ms_p95", "ratio_first_p95"), effects(pairs), zip(*draws)):
            metrics[key] = {"observed": value, "ci95": [percentile(column, 0.025), percentile(column, 0.975)]}
        result[group] = metrics
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("rows", type=Path)
    args = p.parse_args()
    print(json.dumps(summarize([json.loads(line) for line in args.rows.read_text().splitlines()]), indent=2))
