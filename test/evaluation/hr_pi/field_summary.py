"""Summarize a reviewed, complete anonymous FAQ replay, including failed deliveries."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from statistics import median

from test.evaluation.hr_pi.field_index import CASES


def summarize(path):
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    expected = {(c["id"], arm) for c in CASES for arm in ("pi", "baseline")}
    if len(rows) != len(expected) or {(r["id"], r["arm"]) for r in rows} != expected:
        raise ValueError("Paired results must include every frozen case exactly once per arm")
    if not all({"semantic_pass", "grounded_citation", "reviewed_pass"} <= r.keys() for r in rows):
        raise ValueError("Semantic review is required to report the reviewed scores")
    pairs = {(r["id"], r["arm"]): r for r in rows}
    report = {}
    for arm in ("baseline", "pi"):
        sample = [r for r in rows if r["arm"] == arm]
        times = sorted(r["first_ms"] for r in sample)
        report[arm] = {
            "turns": len(sample),
            "delivered": sum(r["error"] is None for r in sample),
            "frozen_fact_matches": sum(r["fact_match"] for r in sample),
            "exclusive_gold_citation": sum(r["citation_match"] for r in sample),
            "frozen_joint": sum(r["correct"] for r in sample),
            "reviewed_facts": sum(r["semantic_pass"] for r in sample),
            "supported_citation": sum(r["grounded_citation"] for r in sample),
            "reviewed_joint": sum(r["reviewed_pass"] for r in sample),
            "first_ms_median": median(times),
            "first_ms_p95_nearest_rank": times[math.ceil(len(times) * 0.95) - 1],
            "by_source_pass": dict(Counter(r["source"] for r in sample if r["reviewed_pass"])),
            "by_topic_pass": dict(Counter(r["group"] for r in sample if r["reviewed_pass"])),
            "errors": dict(Counter(r["error"] for r in sample if r["error"])),
        }
    report["paired_reviewed_joint"] = dict(Counter(f"baseline={pairs[(c['id'], 'baseline')]['reviewed_pass']},pi={pairs[(c['id'], 'pi')]['reviewed_pass']}" for c in CASES))
    report["paired_first_ms_pi_minus_baseline_median"] = median(pairs[(c["id"], "pi")]["first_ms"] - pairs[(c["id"], "baseline")]["first_ms"] for c in CASES)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    print(json.dumps(summarize(parser.parse_args().path), ensure_ascii=False, indent=2))
