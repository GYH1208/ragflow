"""Replay synthetic labelled HR turns through the Python chat stream; see the evaluation report."""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import httpx

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("POLARS_SKIP_CPU_CHECK", "1")
from api.channels.bootstrap import _select_channel_history
from api.db.services.hr_pi_tools import MAX_TURN_SECONDS
from test.evaluation.hr_pi.snapshot import KB, Retriever
from test.unit_test.api.db.services.test_dialog_service_final_answer import _make_dialog
from test.unit_test.api.db.services.test_dialog_service_final_answer import dialog_service as ds

HERE = Path(__file__).parent
CASES = json.loads((HERE / "cases.json").read_text())
HOLDOUT = json.loads((HERE / "holdout.json").read_text())
# Observe the entire Pi/MCP window plus time for the final answer, equally for both arms.
DEADLINE = MAX_TURN_SECONDS + 30
CITATION = re.compile(r"\[(?:ID:)?(\d+)\]")
UNAVAILABLE = {
    "暂时无法完成查询，请稍后重试。",
    "本次资料查询未完成，请稍后重试。",
    "本次意图判断超时，请稍后重试，或补充具体事项和文件名。",
    "本次未能确认对应事项，请补充具体事项和文件名或稍后重试。",
}


class Model:
    """Use RAGFlow's Qwen implementation without tenant billing or traces."""

    max_length = 8192

    def __init__(self, base, key, name):
        from rag.llm.chat_model import LiteLLMBase

        self.backend = LiteLLMBase(key, name, base_url=base, provider="Tongyi-Qianwen", max_retries=0)
        self.calls = []

    async def async_chat(self, system, messages, conf):
        self.calls.append("rewrite" if messages[-1]["content"] == "Output JSON only." else "keywords")
        answer, _tokens = await self.backend.async_chat(system, messages, conf)
        return answer

    async def async_chat_streamly_delta(self, system, messages, conf):
        self.calls.append("answer")
        async for piece in self.backend.async_chat_streamly(system, messages, conf):
            if isinstance(piece, str):
                yield piece


def make_messages(case):
    actor = case.get("actor", "a")
    history = [*case.get("history", []), [actor, "user", case["question"]]]
    result = []
    user_id = None
    for i, (speaker, role, content) in enumerate(history):
        message_id = case["id"] + "-" + str(i)
        item = {"id": message_id, "role": role, "content": content, "sender_id": speaker, "created_at": 1790000000 + i * 10}
        if role == "user":
            user_id = message_id
        else:
            item["id"] = user_id
        result.append(item)
    return result


def check(case, answer, refs):
    clear = CITATION.sub("", answer).strip()
    docs = {d["doc_id"] for d in refs.get("doc_aggs", [])}
    chunks = refs.get("chunks", [])
    cited = {chunks[int(idx)].get("chunk_id") for idx in CITATION.findall(answer) if int(idx) < len(chunks)}
    if clear in UNAVAILABLE or any(re.search(p, clear) for p in case.get("forbid", [])):
        return False
    if "clarify" in case:
        asks_question = bool(re.search(r"[?？]|请.{0,5}(提供|告知|补充|确认|说明|明确|选择|指出)", clear))
        # Offering both city limits unprompted cannot resolve which limit applies to the employee.
        return bool(clear != ds.DEFAULT_NO_EVIDENCE_RESPONSE and asks_question and re.search(case["clarify"], clear))
    if case.get("exact"):
        correct_text = clear == case["exact"]
    else:
        correct_text = all(re.search(p, clear) for p in case["require"])
    return bool(correct_text and docs == {"doc-" + case["chunk"]} and cited == {case["chunk"]})


def prepare(stack, model):
    # Importing the replay helpers must not silence unrelated tests or application logs.
    logger = logging.getLogger()
    stack.callback(logger.setLevel, logger.level)
    logger.setLevel(logging.ERROR)
    fake = SimpleNamespace(id=KB, tenant_id="tenant-synthetic", name="合成制度库", parser_id="general", chunk_num=7, embd_id="local", tenant_embd_id="local")
    dialog = _make_dialog(model)
    dialog.id = "dialog-synthetic"
    dialog.tenant_id = fake.tenant_id
    dialog.kb_ids = [KB]
    dialog.prompt_config.update(system="请只依据本轮知识块简明回答员工的问题，需要说明条件时请说明。\n{knowledge}", lightweight_qa=True, refine_multiturn=True, keyword=True, toc_enhance=True)
    dialog.llm_setting = {"temperature": 0.2, "top_p": 0.75}
    dialog.similarity_threshold, dialog.vector_similarity_weight, dialog.top_n, dialog.top_k = 0.18, 0.5, 12, 2048
    dialog.llm_id = os.environ["HR_PI_MODEL"]
    for obj, name, value in (
        (ds, "get_models", lambda *a, **kw: ([fake], model, None, model, None)),
        (ds, "get_model_type_by_name", lambda *a: ["chat"]),
        (ds, "get_model_config_from_provider_instance", lambda *a: {"model_type": "chat", "max_tokens": 8192, "llm_factory": "Tongyi-Qianwen"}),
        (ds.TenantLangfuseService, "filter_by_tenant", lambda **kw: None),
        (ds.KnowledgebaseService, "get_by_ids", lambda ids: [fake]),
        (ds.KnowledgebaseService, "get_field_map", lambda ids: {}),
        (ds, "label_question", lambda *a: ""),
    ):
        stack.enter_context(patch.object(obj, name, value))
    from api.db.db_models import DB

    stack.enter_context(patch.object(DB, "execute_sql", side_effect=AssertionError("database access during synthetic turn")))
    return dialog


def _pi_error_code(response):
    # Never persist arbitrary model, proxy or gateway messages in evaluation traces.
    try:
        body = response.json()
    except (ValueError, httpx.ResponseNotRead):
        return None
    code = body.get("error") if isinstance(body, dict) else None
    if code in ("invalid_model_decision", "provider_unavailable", "timeout", "overloaded", "unauthorized", "invalid_turn", "body_too_large", "expected_json", "not_found"):
        return code
    return None


@contextmanager
def trace_calls(arm, trace):
    # Observe real decisions and successful/failed MCP calls without substituting their results.
    with ExitStack() as stack:
        refinement = ds.refine_multiturn_question

        async def observed_refinement(*args, **kwargs):
            result = await refinement(*args, **kwargs)
            trace["rewrite_action"] = result.action.value
            return result

        stack.enter_context(patch.object(ds, "refine_multiturn_question", observed_refinement))
        if arm == "pi":
            from api.db.services import hr_pi_service as pi

            real_decide, real_tools = pi.decide, pi.open_tools

            async def observe_decision(*args, **kwargs):
                trace["pi_attempts"] += 1
                started = perf_counter()
                try:
                    result = await real_decide(*args, **kwargs)
                except BaseException as exc:
                    trace["pi_error"] = type(exc).__name__
                    if isinstance(exc, httpx.HTTPStatusError):
                        trace["pi_http_status"] = exc.response.status_code
                        if code := _pi_error_code(exc.response):
                            trace["pi_error_code"] = code
                    raise
                finally:
                    trace["pi_elapsed_ms"] = round((perf_counter() - started) * 1000, 2)
                trace["action"] = result["action"]
                trace["decision_question"] = result["question"]
                if "source_index" in result:
                    trace["source_index"] = result["source_index"]
                return result

            @asynccontextmanager
            async def observe_session(*args, **kwargs):
                async with real_tools(*args, **kwargs) as call:

                    async def observe_tool(name, arguments):
                        trace["tools"].append(name)
                        result = await call(name, arguments)
                        if name == "ragflow_retrieval":
                            trace.setdefault("retrievals", []).append({"question": arguments["question"], "document_ids": arguments["document_ids"], "hits": len(result.get("chunks", []))})
                        if name in {"ragflow_retrieval", "get_document_chunks"}:
                            trace.setdefault("evidence_ids", []).extend(row.get("id") for row in result.get("chunks", []))
                        return result

                    yield observe_tool

            stack.enter_context(patch.object(pi, "decide", observe_decision))
            stack.enter_context(patch.object(pi, "open_tools", observe_session))
        yield


async def measure(case, arm, model, dialog, rep, *, messages=None, session_id=None):
    if messages is None:
        messages = make_messages(case)
    retriever = Retriever()
    model.calls.clear()
    started = perf_counter()
    visible = []
    first = None
    thinking = False
    final_seen = False
    refs = {}
    error = None
    trace = {"pi_attempts": 0, "tools": []}
    try:
        with patch.dict(os.environ, {"HR_PI_ENABLED": "1" if arm == "pi" else "0"}), patch.object(ds.settings, "retriever", retriever, create=True), trace_calls(arm, trace):
            if case.get("group_chat"):
                if arm == "pi":
                    from api.db.services.hr_pi_service import actor_messages

                    messages = actor_messages(messages, case["actor"])
                messages = _select_channel_history(messages, refine_multiturn=True)
            async with asyncio.timeout(DEADLINE):
                async for event in ds.async_chat(dialog, messages, stream=True, quote=True, session_id=session_id or "synthetic-" + case["id"], _channel_disable_thinking=True):
                    if event.get("start_to_think"):
                        thinking = True
                    if event.get("end_to_think"):
                        thinking = False
                    part = event.get("answer") or ""
                    if not thinking and part.strip() and part not in {"<retrieving>", "</retrieving>"}:
                        if first is None and re.search(r"[\w\u4e00-\u9fff]", part):
                            first = perf_counter() - started
                        if event.get("final"):
                            visible = [part]
                        else:
                            visible.append(part)
                    if event.get("final"):
                        refs = event.get("reference") or {}
                        final_seen = True
    except Exception as exc:  # noqa: BLE001 - Preserve every failed arm in the paired denominator and continue the replay.
        error = type(exc).__name__
    elapsed_ms = round((perf_counter() - started) * 1000, 2)
    if arm == "baseline":
        trace["baseline_queries"] = retriever.queries.copy()
    answer = "".join(visible)
    # A protocol/provider error or a bare "try again" gives the employee no substantive reply.
    if "**ERROR**" in answer or answer.strip() in UNAVAILABLE:
        error = "service_error_only"
    delivered = final_seen and first is not None and error is None
    if not delivered and error is None:
        error = "missing_final_or_visible_answer"
    if not isinstance(refs, dict):
        refs = {}
    return {
        "id": case["id"],
        "group": case["group"],
        "repeat": rep,
        "arm": arm,
        "answer": answer,
        "docs": [d["doc_id"] for d in refs.get("doc_aggs", [])],
        "correct": delivered and check(case, answer, refs),
        "first_ms": round((first if delivered else DEADLINE) * 1000, 2),
        "total_ms": elapsed_ms if delivered else DEADLINE * 1000,
        "observed_total_ms": elapsed_ms,
        "error": error,
        "trace": trace,
        "python_calls": model.calls.copy(),
        "python_retrievals": len(retriever.queries),
    }


async def main(args, output):
    arms = ["baseline", "pi"] if args.arm == "both" else [args.arm]
    if "pi" in arms:
        from api.db.services import hr_pi_service  # noqa: F401

        if not all(os.getenv(k) for k in ("HR_PI_URL", "HR_PI_SECRET", "HR_PI_MCP_URL", "HR_PI_MCP_TOKEN")):
            raise RuntimeError("configure the local Pi and synthetic MCP fixture first")
    os.environ.update(HR_PI_TENANT_ID="tenant-synthetic", HR_PI_DIALOG_ID="dialog-synthetic")
    model = Model(os.environ["HR_PI_MODEL_BASE_URL"], os.environ["HR_PI_MODEL_API_KEY"], os.environ["HR_PI_MODEL"])
    suite = CASES if args.suite == "regression" else HOLDOUT
    cases = [case for case in suite if not args.case or case["id"] in args.case]
    if not cases:
        raise ValueError("No case in the selected suite matches the requested IDs")
    with ExitStack() as stack:
        dialog = prepare(stack, model)
        for rep in range(args.repeats):
            for i, case in enumerate(cases):
                for arm in arms if (i + rep) % 2 == 0 else arms[::-1]:
                    result = await measure(case, arm, model, dialog, rep)
                    print(json.dumps(result, ensure_ascii=False), file=output, flush=True)
                    print(case["id"], arm, result["correct"], result["first_ms"], result["error"], file=sys.stderr, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--arm", choices=("baseline", "pi", "both"), default="both")
    p.add_argument("--output", required=True)
    p.add_argument("--suite", choices=("regression", "holdout"), default="regression")
    p.add_argument("--case", action="append", choices=[c["id"] for c in CASES + HOLDOUT])
    p.add_argument("--repeats", type=int, default=1)
    parsed = p.parse_args()
    with Path(parsed.output).open("x", encoding="utf-8") as output:
        asyncio.run(main(parsed, output))
