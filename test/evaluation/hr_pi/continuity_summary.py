"""Summarize the pre-labelled one-to-one follow-ups. Each family has four dependent variants."""

import argparse
import hashlib
import json
import math
from pathlib import Path

from test.evaluation.hr_pi.continuity import CONDITIONS, LABELS


def summarize(rows, labels, expected_hash):
    by_id = {row["id"]: row for row in rows}
    expected = {case["id"] + "-" + condition for case in labels for condition in CONDITIONS}
    if len(by_id) != len(rows) or set(by_id) != expected:
        raise ValueError("Missing or repeated case receipts")
    if any(row["labels_sha256"] != expected_hash or row["channel"] != "p2p" or row["arm"] != "pi" for row in rows):
        raise ValueError("Unexpected case version, arm or destination")
    output = {}
    for condition in CONDITIONS:
        group = [r for r in rows if r["group"] == condition]
        durations = sorted(r["first_ms"] for r in group)
        output[condition] = {
            "n": len(group),
            "correct": sum(r["correct"] for r in group),
            "undelivered": sum(r["error"] is not None for r in group),
            "first_p95_ms": durations[math.ceil(0.95 * len(group)) - 1],
            "failures": [r["id"] for r in group if not r["correct"]],
        }
    output["families_all_four_correct"] = sum(all(by_id[case["id"] + "-" + condition]["correct"] for condition in CONDITIONS) for case in labels)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize([json.loads(line) for line in args.receipts.read_text().splitlines()], json.loads(LABELS.read_text()), hashlib.sha256(LABELS.read_bytes()).hexdigest()), indent=2))
