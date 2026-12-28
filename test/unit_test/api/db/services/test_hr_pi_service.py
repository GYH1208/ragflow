import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.db.services import hr_pi_service as pi


def test_decision_and_tools_share_a_configurable_budget(monkeypatch):
    monkeypatch.delenv("HR_PI_TIMEOUT_SECONDS", raising=False)
    assert pi.seconds_budget() == 60
    for configured, expected in [("15", 15), ("45", 45), ("60", 60), ("120", 60), ("0", 0.1)]:
        monkeypatch.setenv("HR_PI_TIMEOUT_SECONDS", configured)
        assert pi.seconds_budget() == expected


@pytest.mark.asyncio
async def test_mcp_setup_uses_the_deadline_remaining_after_the_decision(monkeypatch):
    closed = False

    @asynccontextmanager
    async def stalled_session(headers):
        nonlocal closed
        try:
            await asyncio.Event().wait()
            yield
        finally:
            closed = True

    monkeypatch.setattr(pi, "open_tools", stalled_session)
    deadline = asyncio.get_running_loop().time() + 0.02
    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await pi.fetch({"action": "retrieval"}, None, None, pi.PiHistory(), "question", {}, pi.Access(), deadline)
    assert closed


def test_gate_requires_enabled_and_both_ids(monkeypatch):
    for name, value in (("HR_PI_TENANT_ID", "t"), ("HR_PI_DIALOG_ID", "h")):
        monkeypatch.setenv(name, value)
    target = SimpleNamespace(tenant_id="t", id="h")
    monkeypatch.delenv("HR_PI_ENABLED", raising=False)
    assert pi.is_target(target)
    assert not pi.enabled(target)
    monkeypatch.setenv("HR_PI_ENABLED", "1")
    assert pi.enabled(target)
    assert not pi.enabled(SimpleNamespace(tenant_id="other", id="h"))
    assert not pi.enabled(SimpleNamespace(tenant_id="t", id="copy", name="人事行政问答"))

    monkeypatch.delenv("HR_PI_DIALOG_ID")
    monkeypatch.delenv("HR_PI_TENANT_ID")
    assert not pi.is_target(target)
    assert not pi.enabled(target)


def test_actor_projection_never_inherits_unattributed_or_other_speaker():
    messages = [
        {"role": "user", "id": "old", "content": "legacy"},
        {"role": "user", "id": "1", "sender_id": "a", "content": "payroll"},
        {"role": "assistant", "id": "1", "content": "private"},
        {"role": "user", "id": "2", "sender_id": "b", "content": "meal"},
        {"role": "assistant", "id": "2", "content": "allowed"},
    ]
    assert [m["content"] for m in pi.actor_messages(messages, "b")] == ["meal", "allowed"]
    assert pi.actor_messages(messages, "") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [False, True])
async def test_pi_decision_uses_4096_tokens_including_current_question(monkeypatch, overflow):
    from rag.prompts import multiturn

    monkeypatch.setattr(multiturn, "num_tokens_from_string", len)
    first = {"role": "user", "content": "补卡"}
    question = "怎么申请"
    answer = {"role": "assistant", "content": "答" * (4096 - len(first["content"]) - len(question) + int(overflow))}
    messages = [first, answer, {"role": "user", "content": question}]
    request = AsyncMock(return_value={"action": "retrieval", "question": question})
    monkeypatch.setattr(pi, "_request_pi", request)

    await pi.decide(messages, question, pi.PiHistory(), {})

    payload = request.await_args.args[0]
    assert payload["question"] == question
    assert payload["history"] == ([answer] if overflow else [first, answer])
    assert multiturn.select_refinement_messages(messages) == messages[-1:]


@pytest.mark.asyncio
async def test_pi_history_keeps_recent_messages_after_an_oversized_entry(monkeypatch):
    from rag.prompts import multiturn

    monkeypatch.setattr(multiturn, "num_tokens_from_string", lambda text: 1)
    messages = [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "a" * 8193},
        {"role": "user", "content": "补卡"},
        {"role": "assistant", "content": "在 EHR 申请"},
        {"role": "user", "content": "入口在哪？"},
    ]
    request = AsyncMock(return_value={"action": "retrieval", "question": "补卡入口在哪？"})
    monkeypatch.setattr(pi, "_request_pi", request)

    await pi.decide(messages, messages[-1]["content"], pi.PiHistory(), {})

    assert request.await_args.args[0]["history"] == messages[2:-1]


def test_references_selected_only_from_active_branch():
    messages = [{"id": "a", "role": "user", "content": "q"}, {"id": "a", "role": "assistant", "content": "answer"}]
    source = {"dataset_id": "kb", "document_id": "doc", "id": "chunk", "content": "fixture", "image_id": "kb-img"}
    references = [{"message_id": "other", "chunks": [{**source, "id": "wrong"}]}, {"message_id": "a", "chunks": [source]}]
    assert [s["id"] for s in pi.PiHistory.from_conversation(messages, references).chunks] == ["chunk"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "sent"), [(100, 100), (2048, 1024), (0, 1)])
async def test_mcp_retrieval_honors_scope_and_preserves_source_fields(configured, sent):
    calls = []

    async def call(name, args):
        calls.append((name, args))
        return {
            "chunks": [
                {"id": "c", "dataset_id": "k", "document_id": "d", "content": "text", "document_keyword": "handbook", "image_id": "k-img"},
                {"id": "x", "dataset_id": "other", "document_id": "d", "content": "outside"},
            ]
        }

    dialog = SimpleNamespace(kb_ids=["k"], top_n=4, top_k=configured, rerank_id="reranker", similarity_threshold=0.2, vector_similarity_weight=0.3)
    result = await pi.execute_tools(call, {"action": "retrieval", "question": "hello"}, dialog, ["d"], pi.PiHistory())
    assert [(c["chunk_id"], c["doc_id"], c["img_id"]) for c in result.chunks] == [("c", "d", "k-img")]
    assert calls[0][1]["document_ids"] == ["d"]
    assert calls[0][1]["dataset_ids"] == ["k"]
    assert calls[0][1]["top_k"] == sent
    assert calls[0][1]["rerank_id"] == "reranker"
    assert dialog.top_k == configured


@pytest.mark.asyncio
async def test_document_scope_blocks_whole_catalog():
    async def never(*args):
        pytest.fail("whole-catalog tool must not run with document scope")

    dialog = SimpleNamespace(kb_ids=["k"])
    result = await pi.execute_tools(never, {"action": "export_document_catalog", "question": "导出完整目录", "dataset_id": "k"}, dialog, ["d"], pi.PiHistory())
    assert result.answer and not result.chunks


def test_edited_browser_answer_cannot_restore_old_source():
    stored = [{"id": "u", "role": "user", "content": "where"}, {"id": "u", "role": "assistant", "content": "A [ID:0]"}]
    submitted = [dict(stored[0], content="changed"), stored[1], {"role": "user", "content": "again?"}]
    ref = {"message_id": "u", "chunks": [{"dataset_id": "k", "document_id": "d", "id": "c"}]}
    assert pi.PiHistory.from_conversation(pi.PiHistory.confirmed_prefix(submitted, stored), [ref]).chunks == []
    assert pi.PiHistory.from_conversation(pi.PiHistory.confirmed_prefix(stored + submitted[-1:], stored), [ref]).chunks


def test_embedded_session_capability_binds_dialog_and_tenant():
    from itsdangerous import BadData

    token = pi.embedded_token("secret", "t", "d", "s")
    assert pi.embedded_session("secret", "t", "d", token) == "s"
    for tenant, dialog in [("other", "d"), ("t", "other")]:
        with pytest.raises(BadData):
            pi.embedded_session("secret", tenant, dialog, token)


@pytest.mark.asyncio
async def test_catalog_uses_mcp_and_filters_dataset_rows():
    calls = []

    async def call(name, args):
        calls.append(name)
        return {"knowledge_bases": [{"dataset_id": "k", "name": "公司制度"}, {"dataset_id": "other", "name": "薪资底稿"}]}

    out = await pi.execute_tools(call, {"action": "list_knowledge_bases", "question": "有哪些库"}, SimpleNamespace(kb_ids=["k"]), None, pi.PiHistory(), datasets={"k": "公司制度"})
    assert calls == ["list_knowledge_bases"]
    assert "公司制度" in out.answer and "薪资底稿" not in out.answer


@pytest.mark.asyncio
async def test_image_followup_confirms_current_binding():
    calls = []
    old = {"id": "c", "document_id": "d", "dataset_id": "k", "content": "旧图", "image_id": "k-old", "document_name": "流程.docx"}

    async def call(name, args):
        calls.append(name)
        if name == "get_document_chunks":
            assert args["chunk_id"] == "c"
            return {"document": {"document_id": "d", "name": "流程.docx"}, "chunks": [{**old, "image_id": "k-new"}]}
        return {"dataset_id": "k", "document_id": "d", "chunk_id": "c"}

    result = await pi.execute_tools(call, {"action": "get_chunk_image", "source_index": 0, "question": "把刚才的图发我"}, SimpleNamespace(kb_ids=["k"]), None, pi.PiHistory([old]))
    assert result.image and result.chunks[0]["img_id"] == "k-new"
    assert calls == ["get_document_chunks", "get_chunk_image"]


@pytest.mark.asyncio
async def test_wrong_topic_and_disabled_chunks_do_not_produce_requested_image():
    async def call(name, args):
        if name == "get_chunk_image":
            pytest.fail("irrelevant and disabled pictures cannot be delivered")
        if name == "search_documents":
            return {"documents": [{"dataset_id": "k", "document_id": "d", "name": "员工手册"}]}
        return {
            "chunks": [
                {"dataset_id": "k", "document_id": "d", "id": "c", "content": "订餐流程图", "image_id": "k-c"},
                {"dataset_id": "k", "document_id": "d", "id": "x", "content": "报销流程图", "image_id": "k-x", "available": False},
            ]
        }

    dlg = SimpleNamespace(kb_ids=["k"], top_n=4, top_k=100, rerank_id="", similarity_threshold=0.2, vector_similarity_weight=0.3)
    result = await pi.execute_tools(call, {"action": "get_chunk_image", "question": "报销流程图", "filename": "员工手册"}, dlg, None, pi.PiHistory())
    assert not result.image and not result.chunks


@pytest.mark.asyncio
async def test_empty_expanded_retrieval_retries_the_independent_question_once():
    calls = []

    async def call(name, args):
        calls.append(args["question"])
        rows = [] if len(calls) == 1 else [{"dataset_id": "k", "document_id": "d", "id": "c", "content": "订餐步骤"}]
        return {"chunks": rows}

    dialog = SimpleNamespace(kb_ids=["k"], top_n=3, top_k=4, rerank_id="", similarity_threshold=0.2, vector_similarity_weight=0.3)
    result = await pi.execute_tools(call, {"action": "retrieval", "question": "怎样订餐"}, dialog, None, pi.PiHistory(), query="怎样订餐,食堂")
    assert calls == ["怎样订餐,食堂", "怎样订餐"] and result.chunks[0]["chunk_id"] == "c"


def test_disabled_frontend_metadata_does_not_block_history_or_tools():
    assert not pi.has_metadata_filter({"method": "disabled", "manual": []})
    assert not pi.has_metadata_filter({"method": "manual", "manual": []})
    assert pi.has_metadata_filter({"method": "manual", "manual": [{"key": "area", "value": "sh"}]})


@pytest.mark.asyncio
async def test_adjacent_meal_policy_retried_and_never_used_as_ordering_evidence():
    calls = []

    async def call(name, args):
        calls.append(args["question"])
        assert args["document_ids"] == ["d"]
        return {"chunks": [{"dataset_id": "k", "document_id": "d", "id": "c", "content": "误餐补贴每周申领"}]}

    dialog = SimpleNamespace(kb_ids=["k"], top_n=3, top_k=4, rerank_id="", similarity_threshold=0.2, vector_similarity_weight=0.3)
    result = await pi.execute_tools(call, {"action": "retrieval", "question": "如何订餐"}, dialog, ["d"], pi.PiHistory(), query="如何订餐,餐食")
    assert calls == ["如何订餐,餐食", "如何订餐"]
    assert not result.chunks


@pytest.mark.asyncio
async def test_export_can_be_polled_only_with_the_saved_job_and_dataset():
    calls = []

    async def call(name, args):
        calls.append((name, args.copy()))
        if "export_id" in args:
            return {"dataset_id": "k", "export_id": "owned", "status": "ready", "download_url": "https://example.invalid/catalog"}
        return {"dataset_id": "k", "export_id": "owned", "status": "processing"}

    dialog = SimpleNamespace(kb_ids=["k"])
    plan = {"action": "export_document_catalog", "dataset_id": "k", "question": "导出完整目录"}
    first = await pi.execute_tools(call, plan, dialog, None, pi.PiHistory())
    assert first.export == {"dataset_id": "k", "export_id": "owned"}
    poll = {**plan, "export_id": "owned"}
    denied = await pi.execute_tools(call, poll, dialog, None, pi.PiHistory())
    assert denied.export is None and len(calls) == 1
    own = await pi.execute_tools(call, poll, dialog, None, pi.PiHistory(export=first.export))
    assert "https://example.invalid/catalog" in own.answer and calls[-1][1] == first.export

    async def corrupt(*args):
        return {"dataset_id": "foreign", "export_id": "elsewhere", "status": "ready", "download_url": "https://example.invalid/other"}

    with pytest.raises(ValueError, match="Export source"):
        await pi.execute_tools(corrupt, poll, dialog, None, pi.PiHistory(export=first.export))


def test_reference_uses_only_requested_metadata_and_unambiguous_dataset_ids(monkeypatch):
    from api.db.services.doc_metadata_service import DocMetadataService
    from api.db.services.hr_pi_tools import normalize_chunks
    from api.utils.reference_metadata_utils import enrich_chunks_with_document_metadata
    from rag.prompts.generator import chunks_format

    row = {"id": "c", "dataset_id": ["k"], "document_id": "doc", "content": "handbook", "document_metadata": {"location": "internal/object", "meta_fields": {"department": "HR", "revision": 8}}}
    ambiguous = {**row, "dataset_id": ["k", "another"], "id": "ambiguous"}
    chunks = normalize_chunks([row, ambiguous], ["k", "another"], None)
    assert [chunk["chunk_id"] for chunk in chunks] == ["c"]
    assert chunks[0]["kb_id"] == "k"
    assert not chunks_format({"chunks": chunks})[0]["document_metadata"]

    monkeypatch.setattr(DocMetadataService, "get_metadata_for_documents", lambda ids, kb: {"doc": {"department": "HR", "revision": 8}})
    enrich_chunks_with_document_metadata(chunks, {"department"})
    assert chunks_format({"chunks": chunks})[0]["document_metadata"] == {"department": "HR"}


@pytest.mark.parametrize(
    ("headers", "dedicated", "expected"),
    [
        ({"x-oneid-access-token": "employee"}, "http://workbuddy.test", "http://workbuddy.test"),
        ({"Authorization": "Bearer caller"}, "http://workbuddy.test", "http://regular.test"),
        ({"x-oneid-access-token": "employee"}, "", "http://regular.test"),
    ],
)
@pytest.mark.asyncio
async def test_open_tools_selects_endpoint_for_authenticated_credential(monkeypatch, headers, dedicated, expected):
    from mcp.client import streamable_http

    monkeypatch.delenv("HR_PI_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("HR_PI_MCP_URL", "http://regular.test")
    monkeypatch.setenv("HR_PI_WORKBUDDY_MCP_URL", dedicated)
    observed = []

    @asynccontextmanager
    async def observe(url, http_client):
        assert http_client.timeout.as_dict() == dict.fromkeys(("connect", "read", "write", "pool"), 60)
        observed.append((url, http_client.headers.get(next(iter(headers)))))
        raise RuntimeError("end test before network access")
        yield

    monkeypatch.setattr(streamable_http, "streamable_http_client", observe)
    with pytest.raises(RuntimeError, match="end test"):
        async with pi.open_tools(headers):
            pytest.fail("unexpected MCP session")
    assert observed == [(expected, next(iter(headers.values())))]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, ["doc-new", "doc-previous"]])
async def test_followup_retries_only_the_selected_authorized_document_after_empty_search(scope):
    previous = {"id": "old", "dataset_id": "kb-a", "document_id": "doc-previous", "document_name": "访客车辆管理.pdf", "content": "旧内容"}
    current = {"id": "new", "dataset_id": "kb-a", "document_id": "doc-previous", "content": "当前依据"}
    calls = []

    async def call(name, args):
        assert name == "ragflow_retrieval"
        calls.append(args)
        if len(calls) == 1:
            return {"chunks": []}
        return {"chunks": [current, {**current, "id": "foreign", "dataset_id": "kb-b"}]}

    dialog = SimpleNamespace(kb_ids=["kb-a", "kb-b"], top_n=3, top_k=10, rerank_id="", similarity_threshold=0.2, vector_similarity_weight=0.3)
    plan = {"action": "retrieval", "question": "入场需要哪个凭证？", "source_index": 0}
    result = await pi.execute_tools(call, plan, dialog, scope, pi.PiHistory([previous]), query="入场需要哪个凭证？,凭证")
    assert len(calls) == 2 and calls[0]["document_ids"] == (scope or [])
    assert calls[1]["dataset_ids"] == ["kb-a"] and calls[1]["document_ids"] == ["doc-previous"]
    assert "访客车辆管理" in calls[1]["question"] and plan["question"] in calls[1]["question"]
    assert [c["content_with_weight"] for c in result.chunks] == ["当前依据"]


@pytest.mark.asyncio
@pytest.mark.parametrize("index,docs", [(None, None), (1, None), (0, ["different"])])
async def test_empty_new_topic_or_unavailable_source_never_reuses_private_history(index, docs):
    previous = {"id": "old", "dataset_id": "kb", "document_id": "previous", "document_name": "上个业务.pdf"}
    calls = []

    async def call(name, args):
        calls.append(args)
        return {"chunks": []}

    dialog = SimpleNamespace(kb_ids=["kb"], top_n=3, top_k=10, rerank_id="", similarity_threshold=0.2, vector_similarity_weight=0.3)
    plan = {"action": "retrieval", "question": "新业务", "source_index": index}
    result = await pi.execute_tools(call, plan, dialog, docs, pi.PiHistory([previous]))
    assert not result.chunks
    assert len(calls) == 1 and calls[0]["document_ids"] == (docs or [])


@pytest.mark.asyncio
async def test_first_hit_wins_without_retry_or_pinning_to_old_source():
    previous = {"id": "old", "dataset_id": "kb", "document_id": "previous", "document_name": "旧流程.pdf"}
    current = {"id": "new", "dataset_id": "kb", "document_id": "new-doc", "content": "新流程"}
    calls = []

    async def call(name, args):
        calls.append(args)
        return {"chunks": [current]}

    dialog = SimpleNamespace(kb_ids=["kb"], top_n=3, top_k=10, rerank_id="", similarity_threshold=0.2, vector_similarity_weight=0.3)
    plan = {"action": "retrieval", "question": "流程调整了吗？", "source_index": 0}
    result = await pi.execute_tools(call, plan, dialog, None, pi.PiHistory([previous]), query="新流程")
    assert len(calls) == 1 and calls[0]["document_ids"] == []
    assert [c["doc_id"] for c in result.chunks] == ["new-doc"]
