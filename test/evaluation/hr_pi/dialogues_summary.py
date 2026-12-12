"""Validate the private-dialogue transcripts and summarize paired outcomes at both grains."""

import argparse
import collections
import hashlib
import json
import math
import random
import statistics
from pathlib import Path

from test.evaluation.hr_pi.dialogues import CASE_SHA256, verify


def distribution(rows, field):
    ms = sorted(row[field] for row in rows)
    return {"n": len(ms), "p50_ms": statistics.median(ms), "p95_ms": ms[math.ceil(0.95 * len(ms)) - 1]}


def paired(entries):
    bins = collections.Counter((bool(a), bool(b)) for a, b in entries)
    return {
        "n": sum(bins.values()),
        "baseline": bins[True, True] + bins[True, False],
        "pi": bins[True, True] + bins[False, True],
        "both": bins[True, True],
        "baseline_only": bins[True, False],
        "pi_only": bins[False, True],
        "neither": bins[False, False],
    }


def paired_interval(script_deltas):
    """Resample complete scripts from each pre-specified group, keeping both arms paired."""
    rng = random.Random(2112)
    draws = []
    for _ in range(5000):
        numerator = denominator = 0
        for v in script_deltas.values():
            for diff, n in rng.choices(v, k=len(v)):
                numerator += diff
                denominator += n
        draws.append(100 * numerator / denominator)
    draws.sort()
    return [round(draws[124], 2), round(draws[4874], 2)]


def read_rows(folder):
    return [json.loads(line) for p in sorted(folder.glob("shard-*.jsonl")) for line in p.read_text().splitlines()]


def summarize(folder, baseline=None):
    meta = json.loads((folder / "run.json").read_text())
    suite = meta.get("suite", "original")
    cases, case_sha = verify(suite)
    scripts = {s["id"]: s for s in cases}
    recorded = read_rows(folder)
    rows = recorded
    if meta.get("pi_only"):
        if not baseline:
            raise ValueError("Supply the paired control folder with --baseline")
        control = json.loads((baseline / "run.json").read_text())
        assert not control.get("pi_only") and control["exit_codes"] == [0] * control["workers"]
        assert all(control[k] == meta[k] for k in ("model", "model_host", "model_path", "case_sha256"))
        assert control.get("corpus_file_sha256", CASE_SHA256) == CASE_SHA256
        assert all(r["arm"] == "pi" for r in recorded)
        rows = recorded + [r for r in read_rows(baseline) if r["arm"] == "baseline"]
    elif baseline:
        raise ValueError("A paired run already includes its own control")
    table = {(r["id"], r["arm"], r["turn"]): r for r in rows}
    assert len(rows) == len(table) == 2 * sum(len(s["turns"]) for s in cases)
    assert meta.get("corpus_file_sha256", CASE_SHA256) == CASE_SHA256
    assert meta["case_sha256"] == case_sha and meta["exit_codes"] == [0] * meta["workers"]
    assert all(r["case_sha256"] == case_sha and r["model"] == meta["model"] for r in rows)
    streams, pairs, categories = [], [], collections.defaultdict(list)
    turn_deltas, script_deltas = collections.defaultdict(list), collections.defaultdict(list)
    history_deltas = collections.defaultdict(list)
    private_histories, actor_returns, first_b, interleaved, foreign_citations = 0, 0, 0, 0, 0
    for script_id, s in scripts.items():
        verdicts = []
        for arm in ("baseline", "pi"):
            history, actor_source_ids = collections.defaultdict(list), collections.defaultdict(set)
            actual = [table[script_id, arm, i] for i in range(1, len(s["turns"]) + 1)]
            for r, gold in zip(actual, s["turns"]):
                assert r["gold"] == gold and r["question"] == gold["question"] and r["chat_type"] == "private"
                assert r["session"] == f"session-{arm}-dm-{script_id}-{gold['actor']}"
                dest = r["destination"]
                assert dest == f"dm-{script_id}-{gold['actor']}"
                actor_history = history[dest]
                expected_ids, assistant_hashes = [], []
                # Channel input contains at most four user messages including the current one.
                for mid, answer, _ in actor_history[-3:]:
                    expected_ids.append(mid)
                    if answer:
                        expected_ids.append(mid)
                        assistant_hashes.append(hashlib.sha256(answer.encode()).hexdigest())
                assert expected_ids == r["history_ids"]
                assert assistant_hashes == r["history_assistant_sha256"]
                allowed = {chunk["id"] for _, _, chunks in actor_history[-3:] for chunk in chunks}
                assert set(r["prior_sources"]) <= allowed
                if actor_history:
                    actor_returns += 1
                if r["group"] == "speaker":
                    interleaved += 1
                    if r["turn"] == 2:
                        first_b += 1
                        assert not actor_history and r["prior_sources"] == []
                    own_docs = set(r["grading"]["cited"])
                    if r["turn"] > 1:
                        # A stale citation has to be seen in another private conversation
                        # AND cannot be the gold source of the current turn.
                        foreign = set().union(*(v for k, v in actor_source_ids.items() if k != dest))
                        foreign_citations += bool(own_docs & (foreign - {gold.get("source")}))
                actor_history.append((f"{r['session']}-{r['turn']}", r["answer"], r["reference_chunks"]))
                actor_source_ids[dest].update(c["id"] for c in r["reference_chunks"])
            private_histories += len(history)
            verdicts.append(all(r["correct"] for r in actual))
        streams.append(verdicts)
        script_deltas[s["group"]].append((int(verdicts[1]) - int(verdicts[0]), 1))
        count = len(s["turns"])
        delta = sum(int(table[script_id, "pi", k]["correct"]) - int(table[script_id, "baseline", k]["correct"]) for k in range(1, count + 1))
        turn_deltas[s["group"]].append((delta, count))
        history_pairs = []
        for step, t in enumerate(s["turns"], 1):
            pair = [table[script_id, arm, step]["correct"] for arm in ("baseline", "pi")]
            if table[script_id, "pi", step]["history_ids"]:
                history_pairs.append(pair)
                categories["turns/with_history"].append(pair)
            else:
                categories["turns/without_history"].append(pair)
            pairs.append(pair)
            categories["turns/" + s["group"]].append(pair)
            if step == 1:
                categories["opener"].append(pair)
            elif suite == "return":
                categories[f"return/step-{step}"].append(pair)
            elif s["group"] != "speaker":
                categories["second/" + s["subtype"]].append(pair)
            else:
                categories[f"private/{s['subtype']}/step-{step}"].append(pair)
        history_deltas[s["group"]].append((sum(int(b) - int(a) for a, b in history_pairs), len(history_pairs)))
        categories["scripts/" + s["group"]].append(verdicts)
    concurrency = []
    for r in recorded:
        concurrency.extend(((r["started"], 1), (r["finished"], -1)))
    peak = current = 0
    for _, change in sorted(concurrency):
        current += change
        peak = max(peak, current)
    arm_stats = {}
    for arm in ("baseline", "pi"):
        selected = [r for r in rows if r["arm"] == arm]
        delivered = [r for r in selected if r["error"] is None]
        facts = [r for r in selected if r["gold"].get("source")]
        clarifications = [r for r in selected if r["gold"].get("clarify")]
        arm_stats[arm] = {
            "fact_turns": len(facts),
            "fact_with_expected_citation": sum(set(r["grading"]["cited"]) == {r["gold"]["source"]} for r in facts),
            "fact_with_no_citation": sum(not r["grading"]["cited"] for r in facts),
            "fact_with_wrong_citation": sum(bool(set(r["grading"]["cited"]) - {r["gold"]["source"]}) for r in facts),
            "clarification_turns": len(clarifications),
            "clarifications_passing_frozen_rubric": sum(r["correct"] for r in clarifications),
            "with_history_first": distribution([r for r in selected if r["history_ids"]], "first_ms"),
            "delivered_first": distribution(delivered, "first_ms"),
            "delivered_total": distribution(delivered, "total_ms"),
            "first": distribution(selected, "first_ms"),
            "total": distribution(selected, "total_ms"),
            "elapsed_in_turns_seconds": round(sum(r["observed_total_ms"] for r in selected) / 1000, 2),
            "errors": dict(collections.Counter(r["error"] or "ok" for r in selected)),
            "actions": dict(collections.Counter(r["trace"].get("action", r["trace"].get("rewrite_action", "unavailable")) for r in selected)),
            "tool_calls": dict(collections.Counter(t for r in selected for t in r["trace"].get("tools", []))),
        }
    return {
        "scripts": paired(streams),
        "turns": paired(pairs),
        "groups": {k: paired(v) for k, v in sorted(categories.items())},
        "paired_script_bootstrap_95pp": {
            "turn_delta_pi_minus_baseline": paired_interval(turn_deltas),
            "with_history_delta_pi_minus_baseline": paired_interval(history_deltas),
            "all_turns_script_delta_pi_minus_baseline": paired_interval(script_deltas),
        },
        "arm": arm_stats,
        "audit": {
            "verified_distinct_private_histories": private_histories,
            "turns_with_prior_own_answer_or_question": actor_returns,
            "interleaved_turns": interleaved,
            "new_b_turns_with_verified_empty_history": first_b,
            "unexpected_other_dm_citation_after_a_prior_turn": foreign_citations,
        },
        "timing": {
            "wall_seconds": round(meta["finished"] - meta["started"], 2),
            "first_to_last_turn_seconds": round(max(r["finished"] for r in recorded) - min(r["started"] for r in recorded), 2),
            "peak_in_flight_async_chat": peak,
        },
        **({"separate_baseline": {"run_sha256": hashlib.sha256((baseline / "run.json").read_bytes()).hexdigest(), "timing_scope": "pi_only"}} if baseline else {}),
        "case_sha256": case_sha,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.folder, args.baseline), ensure_ascii=False, indent=2))
