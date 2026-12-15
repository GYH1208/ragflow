"""HR Pi evidence checks use only authorized chunks from the current turn."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.db.services import hr_pi_service as pi

pytestmark = pytest.mark.asyncio
DIALOG = SimpleNamespace(kb_ids=["k"], top_n=12, top_k=2048, rerank_id="reranker", similarity_threshold=0.18, vector_similarity_weight=0.5)
QUESTION = "出差跨月变更需要重新提交吗？"
PLAN = {"turn_id": "turn", "action": "retrieval", "question": QUESTION}
RETRY = {"action": "retry", "query": "出差申请 行程调整 跨月"}
USE = {"action": "supported", "indices": [0]}


def chunk(key="c", text="出差申请通过后可以调整行程。", score=0.29, **other):
    return {"id": key, "dataset_id": "k", "document_id": "d", "content": text, "similarity": score, **other}


async def run(call, review, **kwargs):
    plan = kwargs.pop("plan", PLAN)
    return await pi.execute_tools(call, plan, DIALOG, ["d"], pi.PiHistory(), review=review, **kwargs)


async def test_strong_hit_and_exact_faq_each_take_one_tool_and_no_review():
    review = AsyncMock()
    for row, exact in [(chunk(text="出差跨月变更需重提申请。", score=0.89), False), (chunk(text="问题：跨月？；回答：是。"), True)]:
        call = AsyncMock(return_value={"chunks": [row]})
        result = await run(call, review, exact_match=lambda chunks, exact=exact: exact)
        assert result.chunks[0]["chunk_id"] == "c"
        call.assert_awaited_once()
    review.assert_not_awaited()


@pytest.mark.parametrize(
    "similarity,rerank_score,expected_reviews",
    [(0.40, 0.51, 0), (0.36, 0.60, 0), (0.39, 0.59, 1), (0.21, 0.0, 1)],
)
async def test_topical_results_require_both_scores_to_be_weak_for_a_review(similarity, rerank_score, expected_reviews):
    call = AsyncMock(return_value={"chunks": [chunk(score=similarity, vector_similarity=rerank_score)]})
    review = AsyncMock(return_value=USE)
    result = await run(call, review)
    assert result.chunks and review.await_count == expected_reviews
    call.assert_awaited_once()


async def test_without_a_reranker_embedding_similarity_cannot_override_a_weak_hit():
    call = AsyncMock(return_value={"chunks": [chunk(vector_similarity=0.95)]})
    review = AsyncMock(return_value=USE)
    dialog = SimpleNamespace(**{**vars(DIALOG), "rerank_id": None})
    await pi.execute_tools(call, PLAN, dialog, ["d"], pi.PiHistory(), review=review)
    review.assert_awaited_once()
    assert "rerank_id" not in call.await_args.args[1]


async def test_nonempty_weak_results_can_lead_to_a_new_scoped_query_and_supported_evidence():
    good = chunk("fresh", "跨月调整需重新提交出差申请。")
    other = chunk("outside", "not authorized", dataset_id="other")
    previous = chunk("previous", "private", document_id="other")
    call = AsyncMock(side_effect=[{"chunks": [chunk(), previous, other]}, {"chunks": [other, previous, good, good, chunk()]}])
    review = AsyncMock(side_effect=[RETRY, {"action": "supported", "indices": [0, 1]}])
    result = await run(call, review)
    assert [r["chunk_id"] for r in result.chunks] == ["fresh", "c"]
    assert [c.args[1]["question"] for c in call.await_args_list] == [QUESTION, RETRY["query"]]
    for name, args in (c.args for c in call.await_args_list):
        assert name == "ragflow_retrieval"
        assert args["dataset_ids"] == ["k"] and args["document_ids"] == ["d"]
        assert args["rerank_id"] == "reranker" and args["top_k"] == 1024
    for i, invocation in enumerate(review.await_args_list):
        question, excerpts, attempted, remaining = invocation.args
        assert question == QUESTION and remaining == 2 - i
        assert len(attempted) == 1 + i
        assert len(excerpts) == 1 + i and all("private" not in t and "not authorized" not in t for t in excerpts)


async def test_pi_can_accept_a_low_scoring_source_without_an_extra_mcp_call():
    call = AsyncMock(return_value={"chunks": [chunk()]})
    review = AsyncMock(return_value=USE)
    result = await run(call, review)
    assert result.chunks and not result.answer
    call.assert_awaited_once()
    review.assert_awaited_once()


async def test_insufficient_expansion_retries_the_standalone_question_and_requires_fresh_support():
    call = AsyncMock(side_effect=[
        {"chunks": [chunk("adjacent", "出差期间的交通补贴。")]},
        {"chunks": [chunk("private", dataset_id="other"), chunk("policy", "跨月变更要重提申请。")]},
    ])
    review = AsyncMock(side_effect=[{"action": "insufficient"}, USE])
    result = await run(call, review, query=QUESTION + ",交通补贴")
    assert [row["chunk_id"] for row in result.chunks] == ["policy"]
    assert [args.args[1]["question"] for args in call.await_args_list] == [QUESTION + ",交通补贴", QUESTION]
    assert call.await_args.args[1]["document_ids"] == ["d"]
    assert review.await_args.args[1] == ["跨月变更要重提申请。", "出差期间的交通补贴。"]
    assert review.await_args.args[-1] == 1


async def test_unsuccessful_standalone_retry_stops_within_the_original_budget():
    call = AsyncMock(return_value={"chunks": [chunk(text="只提到交通补贴。")]})
    result = await run(call, AsyncMock(return_value={"action": "insufficient"}), query=QUESTION + ",交通补贴")
    assert not result.chunks and "不足" in result.answer
    assert call.await_count == 3
    assert "rerank_id" not in call.await_args.args[1]


async def test_missing_filename_can_suggest_scoped_titles_without_claiming_a_match_or_sending_a_file():
    call = AsyncMock(side_effect=[
        {"documents": [], "total_matches": 0},
        {"chunks": [
            chunk("outside", document_id="other", document_keyword="无权查看.doc"),
            chunk("disabled", available=False, document_keyword="停用.doc"),
            chunk("one", document_keyword="出差管理办法.pdf"),
            chunk("two", document_keyword="出差管理办法.pdf"),
        ]},
    ])
    plan = dict(PLAN, action="search_documents", filename="出差申请资料")
    result = await run(call, AsyncMock(), plan=plan)
    assert [c.args[0] for c in call.await_args_list] == ["search_documents", "ragflow_retrieval"]
    assert call.await_args.args[1]["document_ids"] == ["d"]
    assert call.await_args.args[1]["dataset_ids"] == ["k"]
    assert "确认" in result.answer and result.answer.count("出差管理办法.pdf") == 1
    assert "无权" not in result.answer and "停用" not in result.answer
    assert not result.chunks and not result.document and not result.image


async def test_truncated_file_listing_never_uses_semantic_results_as_an_exact_match():
    call = AsyncMock(return_value={"documents": [], "query_info": {"scan_truncated": True}})
    plan = dict(PLAN, action="search_documents", filename="差旅手册")
    result = await run(call, AsyncMock(), plan=plan)
    assert result.answer and not result.document
    call.assert_awaited_once()


async def test_first_page_review_does_not_remove_complementary_conditions():
    call = AsyncMock(return_value={"chunks": [chunk("date", "跨月时限为次日。"), chunk("process", "出差申请需重新提交。")]})
    review = AsyncMock(return_value={"action": "supported", "indices": [1]})
    result = await run(call, review)
    assert [c["chunk_id"] for c in result.chunks] == ["date", "process"]
    call.assert_awaited_once()


async def test_off_topic_high_score_still_triggers_review_and_never_supplies_metadata():
    call = AsyncMock(return_value={"chunks": [chunk(text="仅限班车使用。" * 150, score=0.95, document_metadata={"link": "internal"})]})
    review = AsyncMock(return_value={"action": "insufficient"})
    result = await run(call, review)
    assert not result.chunks and result.answer
    assert review.await_args.args[1] == [("仅限班车使用。" * 150)[:600]]


async def test_adjacent_meal_policy_is_filtered_again_after_pi_retries():
    wrong = chunk(text="误餐补贴可以事后申请。")
    call = AsyncMock(return_value={"chunks": [wrong]})
    review = AsyncMock(side_effect=[{"action": "retry", "query": "工作餐预订"}, {"action": "insufficient"}])
    result = await run(call, review, plan=dict(PLAN, question="在哪订餐？"))
    assert not result.chunks and result.answer and call.await_count == 3
    assert "rerank_id" not in call.await_args.args[1]
    assert all(not c.args[1] for c in review.await_args_list)


async def test_empty_after_refresh_never_restores_a_private_history_chunk():
    prior = {"id": "old", "dataset_id": "k", "document_id": "d", "document_name": "差旅规定", "content": "过期内容"}
    call = AsyncMock(return_value={"chunks": []})
    review = AsyncMock(return_value=RETRY)
    result = await pi.execute_tools(call, dict(PLAN, source_index=0), DIALOG, ["d"], pi.PiHistory([prior]), review=review)
    assert call.await_count == 3 and result.answer and not result.chunks
    assert review.await_args.args[1] == [] and review.await_args.args[3] == 1
    assert "过期内容" not in str(review.await_args)


async def test_distinct_retries_share_a_three_call_limit_even_when_search_is_empty():
    call = AsyncMock(return_value={"chunks": []})
    review = AsyncMock(side_effect=[RETRY, {"action": "retry", "query": "变更申请规则"}])
    result = await run(call, review)
    assert not result.chunks and result.answer
    assert call.await_count == 3 and review.await_count == 2


@pytest.mark.parametrize(
    "invalid",
    [
        {"action": "retry", "query": " 出差跨月变更需要重新提交吗? "},
        {"action": "retry", "query": "  "},
        {"action": "document", "filename": "其他手册"},
        {"action": "supported", "indices": [False]},
        {"action": "supported", "indices": [12]},
        {"action": "export_document_catalog"},
        {"action": "insufficient"},
    ],
)
async def test_invalid_unrelated_or_unconfirmed_review_never_grants_access_or_returns_weak_evidence(invalid):
    call = AsyncMock(return_value={"chunks": [chunk()]})
    result = await run(call, AsyncMock(return_value=invalid))
    assert result.answer and not result.chunks
    call.assert_awaited_once()


async def test_second_retry_does_not_repeat_the_first_or_exceed_the_initial_tool_budget():
    call = AsyncMock(side_effect=[{"chunks": []}, {"chunks": [chunk()]}, {"chunks": [chunk("another")]}])
    review = AsyncMock(side_effect=[RETRY, {"action": "retry", "query": "第四次"}])
    result = await run(call, review, query=QUESTION + ",出差")
    assert call.await_count == 3 and not result.chunks and result.answer
    assert [c.args[-1] for c in review.await_args_list] == [1, 0]


async def test_unresolved_after_changed_keywords_can_recover_a_late_unranked_hit():
    first = [chunk(str(i)) for i in range(12)]
    last = [chunk("alt-" + str(i), "补充条款 " + str(i)) for i in range(12)]
    call = AsyncMock(side_effect=[{"chunks": first}, {"chunks": first}, {"chunks": last}])
    review = AsyncMock(side_effect=[RETRY, {"action": "insufficient"}, {"action": "supported", "indices": [18]}])
    result = await run(call, review, query=QUESTION + ",行程")
    assert [c.args[1].get("rerank_id") for c in call.await_args_list] == ["reranker", "reranker", None]
    assert call.await_args.args[1]["question"] == QUESTION
    assert call.await_args.args[1]["document_ids"] == ["d"] and call.await_args.args[1]["dataset_ids"] == ["k"]
    assert review.await_args.args[-1] == 0 and len(review.await_args.args[1]) == 24
    assert [r["chunk_id"] for r in result.chunks] == ["alt-9"]
    assert DIALOG.rerank_id == "reranker"


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_explicit_document_uses_two_remaining_calls_and_never_reads_ambiguous_files(ambiguous):
    plan = dict(PLAN, question="《差旅手册》里跨月怎么处理？")
    doc = {"dataset_id": "k", "document_id": "d", "name": "差旅手册.pdf"}
    call = AsyncMock(
        side_effect=[
            {"chunks": [chunk()]},
            {"documents": [doc], "query_info": {"scan_truncated": ambiguous}},
            {"document": doc, "chunks": [chunk("policy", "差旅手册规定跨月要重提。"), chunk("leak", document_id="other")]},
        ]
    )
    review = AsyncMock(side_effect=[{"action": "document", "filename": "差旅手册"}, USE])
    result = await run(call, review, plan=plan)
    if ambiguous:
        assert result.answer and not result.chunks and call.await_count == 2
    else:
        assert [c.args[0] for c in call.await_args_list] == ["ragflow_retrieval", "search_documents", "get_document_chunks"]
        assert call.await_args_list[-1].args[1]["document_id"] == "d"
        assert [r["chunk_id"] for r in result.chunks] == ["policy"]


async def test_review_and_mcp_share_the_original_deadline(monkeypatch):
    @asynccontextmanager
    async def session(headers):
        yield AsyncMock(return_value={"chunks": [chunk()]})

    async def stalled(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(pi, "open_tools", session)
    monkeypatch.setattr(pi, "review_evidence", stalled)
    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await pi.fetch(PLAN, DIALOG, None, pi.PiHistory(), QUESTION, {}, pi.Access(), asyncio.get_running_loop().time() + 0.04)


async def test_failed_initial_pi_decision_stays_exact_only(monkeypatch):
    @asynccontextmanager
    async def session(headers):
        yield AsyncMock(return_value={"chunks": [chunk()]})

    review = AsyncMock()
    monkeypatch.setattr(pi, "open_tools", session)
    monkeypatch.setattr(pi, "review_evidence", review)
    await pi.fetch({"action": "retrieval", "question": QUESTION}, DIALOG, None, pi.PiHistory(), QUESTION, {}, pi.Access(), asyncio.get_running_loop().time() + 1)
    review.assert_not_awaited()
