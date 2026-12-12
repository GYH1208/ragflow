"""Compare two Pi-only replays without substituting either one for a Python baseline."""

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from test.evaluation.hr_pi import continuity_summary
from test.evaluation.hr_pi.continuity import LABELS
from test.evaluation.hr_pi.dialogues import CASE_SHA256, digest, scoring, verify
from test.evaluation.hr_pi.dialogues_summary import distribution, paired_interval, read_rows


def load_dialogues(folder, suite):
    scripts, expected_sha = verify(suite)
    meta = json.loads((folder / "run.json").read_text())
    if not (meta["pi_only"] and meta["suite"] == suite and meta["case_sha256"] == expected_sha and meta["corpus_file_sha256"] == CASE_SHA256 and meta["exit_codes"] == [0] * meta["workers"]):
        raise ValueError(f"Invalid or incomplete run: {folder}")
    rows = read_rows(folder)
    table = {(r["id"], r["turn"]): r for r in rows}
    expected = {(s["id"], i) for s in scripts for i in range(1, len(s["turns"]) + 1)}
    if len(rows) != len(table) or set(table) != expected:
        raise ValueError("Missing or duplicate dialogue turns")
    for script in scripts:
        histories = defaultdict(list)
        for i, gold in enumerate(script["turns"], 1):
            row = table[script["id"], i]
            dest = f"dm-{script['id']}-{gold['actor']}"
            session = f"session-pi-{dest}"
            if (
                row["model"] != meta["model"]
                or row["case_sha256"] != expected_sha
                or row["arm"] != "pi"
                or row["trace"]["pi_attempts"] != 1
                or row["chat_type"] != "private"
                or row["session"] != session
                or row["destination"] != dest
                or row["actor"] != gold["actor"]
                or row["gold"] != gold
                or row["question"] != gold["question"]
                or row["group"] != script["group"]
            ):
                raise ValueError(f"Unexpected input or model: {session} turn {i}")
            prior = histories[dest][-3:]
            ids = [mid for mid, answer, _ in prior for _repeat in range(2 if answer else 1)]
            hashes = [hashlib.sha256(answer.encode()).hexdigest() for _, answer, _ in prior if answer]
            allowed = {c["id"] for _, _, chunks in prior for c in chunks}
            if row["history_ids"] != ids or row["history_assistant_sha256"] != hashes or not set(row["prior_sources"]) <= allowed:
                raise ValueError(f"History mismatch: {session} turn {i}")
            passed, details = scoring(gold, row["answer"], {"chunks": row["reference_chunks"]})
            if details != row["grading"] or row["correct"] != (passed and not row["error"]):
                raise ValueError(f"Scoring mismatch: {session} turn {i}")
            histories[dest].append((f"{session}-{i}", row["answer"], row["reference_chunks"]))
    return meta, table


def summarize_turns(table):
    groups = defaultdict(list)
    scripts = defaultdict(list)
    for (script_id, step), row in table.items():
        scripts[script_id].append(row["correct"])
        groups["all"].append(row)
        groups["with_history" if row["history_ids"] else "first_contact"].append(row)
        if "clarify" in row["gold"]:
            groups["clarify_personal" if row["group"] == "followup" else "clarify_business"].append(row)
        if row["group"] == "return":
            groups[f"step_{step}"].append(row)
        elif row["history_ids"]:
            groups[row["group"]].append(row)
    result = {}
    for name, items in groups.items():
        result[name] = {
            "n": len(items),
            "correct": sum(r["correct"] for r in items),
            "errors": sum(bool(r["error"]) for r in items),
            "first_ms": distribution(items, "first_ms"),
            "total_ms": distribution(items, "total_ms"),
        }
    facts = [r for r in table.values() if "source" in r["gold"]]
    result["fact_citations"] = {
        "n": len(facts),
        "matched": sum(set(r["grading"]["cited"]) == {r["gold"]["source"]} for r in facts),
        "wrong": sum(bool(set(r["grading"]["cited"]) - {r["gold"]["source"]}) for r in facts),
    }
    result["complete_scripts"] = {"n": len(scripts), "correct": sum(all(v) for v in scripts.values())}
    return result


def compare(control, candidate):
    if control.keys() != candidate.keys():
        raise ValueError("Unpaired turns")
    out = {}
    for name in ("all", "history"):
        deltas = defaultdict(list)
        for key, a in control.items():
            if name == "history" and not a["history_ids"]:
                continue
            b = candidate[key]
            deltas[a["group"], key[0]].append(int(b["correct"]) - int(a["correct"]))
        strata = defaultdict(list)
        for (group, _), values in deltas.items():
            strata[group].append((sum(values), len(values)))
        flat = [v for values in deltas.values() for v in values]
        out[name] = {
            "n": len(flat),
            "gained": flat.count(1),
            "lost": flat.count(-1),
            "delta_pp": round(100 * sum(flat) / len(flat), 2),
            "delta_95pp": paired_interval(strata),
        }
    return out


def report(control, candidate):
    result = {}
    for suite, suffix in (("original", ""), ("return", "return")):
        old, a = load_dialogues(control / suffix, suite)
        new, b = load_dialogues(candidate / suffix, suite)
        for key in ("workers", "model_host", "model_path"):
            if old[key] != new[key]:
                raise ValueError(f"Unmatched setting: {key}")
        versions = [meta["source_sha256_at_launch"] for meta in (old, new)]
        changes = sorted(k for k in set(versions[0]) | set(versions[1]) if versions[0].get(k) != versions[1].get(k))
        if set(changes) - {"agent/hr_pi/server.mjs"}:
            raise ValueError(f"Unexpected source changes: {changes}")
        result[suite] = {
            "changed_files": changes,
            "control": {"model": old["model"], **summarize_turns(a)},
            "candidate": {"model": new["model"], **summarize_turns(b)},
            "paired": compare(a, b),
        }
    for name, folder in (("control", control), ("candidate", candidate)):
        rows = [json.loads(line) for line in (folder / "continuity.jsonl").read_text().splitlines()]
        result[name] = {"folder": folder.name, "boundaries": continuity_summary.summarize(rows, json.loads(LABELS.read_text()), digest(LABELS))}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("control", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    print(json.dumps(report(args.control, args.candidate), indent=2, ensure_ascii=False))
