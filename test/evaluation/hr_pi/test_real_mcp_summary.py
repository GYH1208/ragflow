"""Invariants for the offline comparison of production retrieval traces."""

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
