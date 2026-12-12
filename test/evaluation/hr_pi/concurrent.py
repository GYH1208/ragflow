"""Release four synthetic actors simultaneously into independent Python streams and one shared Pi server."""

import argparse
import asyncio
import json
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter

ACTORS = ("employee-a", "employee-b", "employee-c", "employee-d")
BATCHES = (
    ("card-faq", "file-faq", "group-same-speaker", "named-doc"),
    ("group-new-speaker", "named-doc", "card-faq", "file-faq"),
)


def join_gate(gate):
    global start_gate
    start_gate = gate


async def replay_actor(slot):
    from test.evaluation.hr_pi.replay import CASES, Model, make_messages, measure, prepare

    os.environ.update(HR_PI_TENANT_ID="tenant-synthetic", HR_PI_DIALOG_ID="dialog-synthetic")
    model = Model(os.environ["HR_PI_MODEL_BASE_URL"], os.environ["HR_PI_MODEL_API_KEY"], os.environ["HR_PI_MODEL"])
    labels = {c["id"]: c for c in CASES}
    receipts = []
    with ExitStack() as stack:
        dialog = prepare(stack, model)
        for batch, case_names in enumerate(BATCHES, start=1):
            case_id = case_names[slot]
            actor = ACTORS[slot]
            group = f"synthetic-group-{batch}"
            history = [
                [ACTORS[3], "user", "我刚问的是员工档案调阅。"],
                [ACTORS[3], "assistant", "此前讨论的是档案调阅。"],
                [ACTORS[2], "user", "营业执照借用如何办理？"],
                [ACTORS[2], "assistant", "本次谈的是营业执照借用。"],
            ]
            case = {**labels[case_id], "actor": actor, "group_chat": True}
            messages = make_messages({**case, "id": group, "history": history})
            messages[-1]["id"] = f"{group}-{actor}"
            start_gate.wait(timeout=120)
            start = perf_counter()
            result = await measure(case, "pi", model, dialog, batch - 1, messages=messages, session_id=group)
            finish = perf_counter()
            expected = ["doc-" + case["chunk"]] if "chunk" in case else []
            receipts.append({**result, "group_id": group, "actor": actor, "expected_docs": expected, "own_source_matched": result["docs"] == expected, "start": start, "finish": finish})
    return receipts


def worker(slot):
    return asyncio.run(replay_actor(slot))


def run(output):
    ctx = multiprocessing.get_context("spawn")
    gate = ctx.Barrier(len(ACTORS))
    with ProcessPoolExecutor(max_workers=len(ACTORS), mp_context=ctx, initializer=join_gate, initargs=(gate,)) as pool:
        receipts = list(pool.map(worker, range(len(ACTORS))))
    for i, batch in enumerate(zip(*receipts), start=1):
        first_start = min(r["start"] for r in batch)
        wall = max(r["finish"] for r in batch) - first_start
        skew = max(r["start"] for r in batch) - first_start
        for row in batch:
            row["start_offset_ms"] = round((row.pop("start") - first_start) * 1000, 2)
            row.pop("finish")
        result = {"batch": i, "wall_ms": round(wall * 1000, 2), "start_skew_ms": round(skew * 1000, 2), "rows": batch}
        print(json.dumps(result, ensure_ascii=False), file=output, flush=True)
        print(f"Batch {i}: {sum(r['correct'] for r in batch)}/4 correct, {result['wall_ms']} ms")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", required=True, type=Path)
    args = p.parse_args()
    with args.output.open("x", encoding="utf-8") as output:
        run(output)
