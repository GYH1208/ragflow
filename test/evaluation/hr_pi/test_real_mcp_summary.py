"""Invariants for the offline comparison of production retrieval traces."""

from test.evaluation.hr_pi.active_retrieval_summary import answer_timings, comparison
from test.evaluation.hr_pi.real_mcp_summary import paired_metrics, timings


def test_compare_same_completed_questions_separately_from_all_attempts():
    rows = [
        {"ranked": [{"first_match": 2}], "unranked": {"first_match": 1}},
        {"ranked": [], "unranked": {"first_match": 3}},
        {"ranked": [{"first_match": 1}], "control_error": "ReadTimeout"},
        {"ranked": [{"first_match": None}], "unranked": {"first_match": None}},
        {"ranked": [{"first_match": 12}], "unranked": {"first_match": None}},
    ]
    report = paired_metrics(rows)
    assert report["n"] == 5
    assert report["completed"] == [4, 4]
    assert report["all_control"]["top3"] == 2
    assert report["all_ranked"]["top1"] == 1
    assert report["paired_n"] == 3
    assert report["paired_ranked"] == {"top1": 0, "top3": 1, "top12": 2}
    assert report["paired_control"] == {"top1": 1, "top3": 1, "top12": 1}
    assert report["ranked_better"] == report["ranked_worse"] == report["tied_including_both_missed"] == 1


def test_latency_uses_observed_values_and_nearest_rank_tail():
    assert timings([None]) == {"n": 0}
    assert timings([*range(20), None]) == {"n": 20, "p50_ms": 9.5, "p95_ms": 18, "max_ms": 19}


def test_active_retrieval_latency_pairs_same_case_and_keeps_errors_in_the_denominator():
    def turn(ms, reviews=()):
        return {"status": "answer" if ms else "error", "joint": bool(ms), "answer_terms": bool(ms), "cited_terms": bool(ms), "first_ms": ms, "tool_calls": 1, "reviews": reviews}

    rows = [
        {"before": turn(10), "after": turn(20)},
        {"before": turn(20), "after": turn(90, ["supported"])},
        {"before": turn(100), "after": turn(110)},
        {"before": turn(5), "after": turn(None)},
    ]
    report = comparison(rows)
    assert report["n"] == 4 and report["after"]["joint"] == 3
    assert report["after"]["outcomes"] == {"answer": 3, "error": 1}
    assert report["after"]["first"]["n"] == 3 and report["after"]["reviews"] == 1
    assert report["paired_difference_median_ms"] == 10
    assert comparison([])["paired_difference_median_ms"] is None


def test_review_time_is_already_inside_fetch_and_clarification_is_separate():
    answered = {"status": "answer", "decision_ms": 15, "fetch_ms": 20, "review_ms": [7], "first_ms": 50}
    report = answer_timings([answered, dict(answered, status="clarify"), dict(answered, first_ms=None)])
    assert report["first"]["n"] == 1
    assert report["fetch_including_review"]["p50_ms"] == 20
    assert report["other_until_first"]["p50_ms"] == 15
