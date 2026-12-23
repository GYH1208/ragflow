from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.db.services import hr_pi_service as pi

pytestmark = pytest.mark.asyncio
DIALOG = SimpleNamespace(kb_ids=["kb"], top_n=12, top_k=2048, rerank_id="rank", similarity_threshold=0.18, vector_similarity_weight=0.5)
PATH = "手机企业微信→工作台→半岛EHR系统→我的假勤→补签→填写补签明细"
NORMAL = "离职交接手续办妥后，由人力资源部门进行工资、五险一金及相关费用的结算。"
SPECIAL = "试用期员工离职当日，年度旅游费用按实际工作月份核算。"
WEAK = "EHR系统提交补卡，缺卡三天内处理。"
YES = {"action": "supported", "indices": [0]}


def c(key, text, doc="doc", kb="kb", **kwargs):
    return dict(id=key, dataset_id=kb, document_id=doc, content=text, similarity=0.47, vector_similarity=0.72, **kwargs)


async def run(q, pages, review=None, exact=None):
    call = AsyncMock(side_effect=[{"chunks": rows} for rows in pages])
    result = await pi.execute_tools(call, {"action": "retrieval", "question": q}, DIALOG, ["doc"], pi.PiHistory(), review=review, exact_match=exact)
    assert call.await_count <= 3
    for item in call.await_args_list:
        assert item.args[0] == "ragflow_retrieval" and item.args[1]["dataset_ids"] == ["kb"] and item.args[1]["document_ids"] == ["doc"]
    return result, call


@pytest.mark.parametrize("q", ["补卡申请在 EHR 系统的哪里提交，入口在哪？", "补签申请在什么地方提交？", "我漏打卡了，补卡入口在哪儿？"])
async def test_high_score_still_needs_the_actual_menu(q):
    first = [c("a", WEAK), c("b", "手机企业微信→工作台→半岛EHR系统→我的假勤→补签统计")]
    other = [c("bad", PATH, "outside"), c("bad2", PATH, kb="private"), c("blocked", PATH, available=0), c("valid", PATH), c("valid", PATH)]
    result, call = await run(q, [first, other], AsyncMock(return_value=YES))
    assert result.chunks[0]["chunk_id"] == "valid"
    assert sum(x["chunk_id"] == "valid" for x in result.chunks) == 1
    assert all(x["doc_id"] == "doc" and x["kb_id"] == "kb" for x in result.chunks)
    assert call.await_count == 2


async def test_query_stats_never_uses_submission_instead():
    result, _ = await run("补签次数在哪查？", [[c("a", PATH)], [c("b", "企业微信→工作台→半岛EHR系统→我的假勤→补签统计")]], AsyncMock(return_value=YES))
    assert result.chunks[0]["chunk_id"] == "b"


async def test_system_entry_can_be_located_in_another_process():
    result, _ = await run("工作日加班申请需在EHR系统提交，EHR系统的登录入口在哪里", [[c("a", "加班通过EHR申请")], [c("b", "企业微信→工作台→半岛EHR系统→请假")]], AsyncMock(return_value=YES))
    assert result.chunks[0]["chunk_id"] == "b"


@pytest.mark.parametrize(
    "q", ["补签最晚可以补几天", "我怎么查EHR密码？", "补签劳动合同的入口在哪", "离职当天食堂福利还有吗", "自动离职有没有福利", "离职后旅游福利怎么算", "离职福利里的商业保险在哪天到期"]
)
async def test_specific_requests_do_not_trigger_the_generic_search(q):
    review = AsyncMock(return_value=YES)
    result, call = await run(q, [[c("a", q + " 相关操作。")]], review)
    assert call.await_count == 1 and result.chunks[0]["chunk_id"] == "a"
    review.assert_not_awaited()


async def test_reuse_existing_path_and_skip_exact_faq_and_disabled_pi():
    for text, review, exact in [(PATH, AsyncMock(), None), (WEAK, None, None), (WEAK, AsyncMock(), lambda _: True)]:
        result, call = await run("补卡入口在哪？", [[c("a", text)]], review, exact)
        assert result.chunks and call.await_count == 1
        if review:
            review.assert_not_awaited()


async def test_only_return_confirmed_evidence_not_tourism():
    review = AsyncMock(return_value=YES)
    result, call = await run("离职当日的员工福利怎么处理", [[c("a", SPECIAL), c("b", NORMAL)]], review)
    assert [x["chunk_id"] for x in result.chunks] == ["b"]
    assert review.await_count == 1 and "结算" in review.await_args.args[0]
    assert call.await_count == 1 and result.chunks[0]["content_with_weight"] == NORMAL


async def test_broad_query_can_find_the_settlement_clause_without_asserting_same_day():
    result, call = await run("离职当日福利怎么处理？", [[c("a", SPECIAL)], [c("b", NORMAL)]], AsyncMock(return_value=YES))
    assert [r["chunk_id"] for r in result.chunks] == ["b"] and call.await_count == 2
    assert "当天结清" not in result.answer


@pytest.mark.parametrize("plan", [{"action": "supported", "indices": [1]}, {"action": "supported", "indices": [True]}, {"action": "insufficient"}])
async def test_no_partial_answer_when_reference_is_invalid(plan):
    result, _ = await run("离职当日福利怎么处理？", [[c("a", NORMAL)]], AsyncMock(return_value=plan))
    assert result.answer and not result.chunks


async def test_review_uses_real_zero_based_indices_within_original_budget(monkeypatch):
    request = AsyncMock(return_value=YES)
    monkeypatch.setattr(pi, "_request_pi", request)
    for count in [1, 12, 24]:
        original = ["甲" * (7200 // max(12, count)) for _ in range(count)]
        await pi.review_evidence("问题", original, ["查询"], 0)
        entries = request.await_args.args[0]["review"]["evidence"]
        assert all(x.startswith(f"【片段下标 {i}】") and "甲" in x for i, x in enumerate(entries))
        assert sum(map(len, entries)) <= 7200 and max(map(len, entries)) <= 600
        assert all(x.startswith("甲") for x in original)


async def test_location_only_prompts_do_not_get_unrelated_approval_examples():
    wrong = c("sidebar", "审批页面选择单据并填表，适用于某部门。")
    correct = c("valid", "请假操作路径：企业微信→工作台→半岛EHR系统→请假→填写请假明细。")
    result, _ = await run("在哪里请假", [[wrong, correct]], AsyncMock(return_value=YES))
    assert [x["chunk_id"] for x in result.chunks] == ["valid"]


async def test_other_parts_of_a_compound_query_are_not_dropped():
    limit = c("limit", "请假需在规定时限提交。")
    correct = c("valid", "请假路径：工作台→半岛EHR系统→请假。")
    result, _ = await run("请假在哪里提交，时限多长？", [[limit, correct]], AsyncMock(return_value=YES))
    assert {x["chunk_id"] for x in result.chunks} == {"limit", "valid"}


async def test_whole_numbered_scope_does_not_carry_over_a_different_subject():
    original = "5.3.4自动离职人员另行规定。\n5.3.5" + NORMAL + "\n5.3.6财产损坏时另行处理。"
    result, _ = await run("离职当日福利怎么处理？", [[c("page", original)]], AsyncMock(return_value=YES))
    assert len(result.chunks) == 1 and result.chunks[0]["content_with_weight"] == "5.3.5" + NORMAL
    assert result.chunks[0]["chunk_id"] == "page" and result.chunks[0]["doc_id"] == "doc"


async def test_keep_qualifiers_and_unstructured_settlement_text():
    for original in ["离职通知。" + NORMAL + "另有约定的，按约定执行。", "5.4.1" + NORMAL + "\n特殊岗位另有约定的按约定处理。"]:
        result, _ = await run("离职当日福利怎么处理？", [[c("page", original)]], AsyncMock(return_value=YES))
        assert result.chunks[0]["content_with_weight"] == original


@pytest.mark.parametrize("object_name", ["门禁卡", "工牌", "工作证", "饭卡", "社保卡"])
async def test_do_not_redirect_lost_credentials_to_attendance(object_name):
    other = c("other", f"丢失{object_name}须先登记。")
    result, call = await run(f"{object_name}丢了去哪里补卡？", [[other, c("clock", PATH)]], AsyncMock(return_value=YES))
    assert result.chunks[0]["chunk_id"] == "other"
    assert call.await_count == 1


async def test_preserve_both_topics_and_their_sources():
    pay = c("pay", "电脑企业微信→工作台→EHR办公系统→导航台→我的工资")
    detail = c("structure", "工资结构可查阅薪酬确认单。")
    result, _ = await run("工资条或者工资结构在哪里看？", [[detail, pay]], AsyncMock(return_value=YES))
    assert {r["chunk_id"] for r in result.chunks} == {"structure", "pay"}


async def test_distinguish_menu_from_unrelated_next_sentence():
    noise = c("other", "路径：工作台→我的工资。补卡应在三天内办理。")
    result, _ = await run("补卡入口在哪里？", [[noise], [c("p", PATH)]], AsyncMock(return_value=YES))
    assert [r["chunk_id"] for r in result.chunks] == ["p"]


async def test_route_must_match_requested_device():
    result, _ = await run("电脑端EHR入口在哪里？", [[c("mobile", PATH)], [c("desktop", "电脑企业微信→工作台→EHR办公系统→导航台→我的工资")]], AsyncMock(return_value=YES))
    assert [r["chunk_id"] for r in result.chunks] == ["desktop"]


async def test_travel_application_word_break():
    result, _ = await run("出差的申请在哪里提交？", [[c("info", "提交出差申请需审批")], [c("travel", "企业微信—工作台—费控—申请单—出差申请单")]], AsyncMock(return_value=YES))
    assert result.chunks[0]["chunk_id"] == "travel"


async def test_do_not_hide_exception_in_following_clause():
    original = "5.3.4" + NORMAL + "\n5.3.5但派驻人员须另行办理。"
    result, _ = await run("离职当日福利怎么处理？", [[c("page", original)]], AsyncMock(return_value=YES))
    assert result.chunks[0]["content_with_weight"] == original


async def test_keep_direct_exit_policy_if_available():
    result, _ = await run("离职当日福利怎么处理？", [[c("direct", "正常离职当日的员工福利按当月在职天数折算。"), c("other", NORMAL)]], AsyncMock(return_value=YES))
    assert "direct" in {item["chunk_id"] for item in result.chunks}


@pytest.mark.parametrize("q", ["补签最晚能补几天？", "漏打卡最迟几天内补签？"])
async def test_explicit_attendance_deadline_replaces_stale_overtime_topic(monkeypatch, q):
    history = [{"role": "user", "content": "加班怎么提交"}, {"role": "assistant", "content": "请提交加班申请"}, {"role": "user", "content": q}]
    plan = {"turn_id": "x", "action": "retrieval", "question": "加班申请补签最晚能补几天？", "keywords": ["加班申请"], "source_index": 0}
    monkeypatch.setattr(pi, "_request_pi", AsyncMock(return_value=plan))
    decision = await pi.decide(history, q, pi.PiHistory(), {})
    assert decision == {"turn_id": "x", "question": q, "action": "retrieval"}


@pytest.mark.parametrize("q", ["这种情况最晚几天？", "加班申请补签最晚能补几天？", "那加班呢？", "补签合同最晚几天？"])
async def test_do_not_override_actual_follow_ups(monkeypatch, q):
    plan = {"turn_id": "x", "action": "retrieval", "question": "加班申请补签最晚能补几天？", "keywords": ["加班申请"]}
    monkeypatch.setattr(pi, "_request_pi", AsyncMock(return_value=plan))
    decision = await pi.decide([{"role": "user", "content": q}], q, pi.PiHistory(), {})
    assert decision == plan


async def test_second_link_to_usage_statistics_is_not_submission():
    stats = c("stats", "补签次数查询路径：工作台→EHR系统→补签统计\n也可从工作台→EHR系统→补签→最上方了解更多")
    result, _ = await run("去哪里提交补卡？", [[stats], [c("valid", PATH)]], AsyncMock(return_value=YES))
    assert [r["chunk_id"] for r in result.chunks] == ["valid"]


async def test_weak_route_does_not_suppress_evidence_review():
    weak = {**c("weak", PATH), "similarity": 0.2, "vector_similarity": 0.3}
    review = AsyncMock(return_value={"action": "insufficient"})
    result, _ = await run("补签在哪里提交？", [[weak]], review)
    assert review.await_count == 1 and not result.chunks


async def test_compound_request_preserves_other_action():
    day_off = c("other", "请假操作指南另见手册。")
    result, _ = await run("补签和请假在哪里办理？", [[day_off, c("valid", PATH)]], AsyncMock(return_value=YES))
    assert {r["chunk_id"] for r in result.chunks} == {"valid", "other"}
