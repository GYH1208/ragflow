"""Prevent comparing non-equivalent runs or counting a new employee as a follow-up."""

from pathlib import Path

import pytest

from test.evaluation.hr_pi import model_comparison as comparison

CONTROL = Path(__file__).parent / "results" / "2026-12-12-followup-context"


def test_private_history_and_frozen_gold():
    _, turns = comparison.load_dialogues(CONTROL, "original")
    stats = comparison.summarize_turns(turns)
    assert stats["with_history"]["n"] == 80
    assert stats["with_history"]["correct"] == 74
    assert stats["clarify_personal"]["n"] == 8
    assert stats["clarify_business"]["n"] == 8
    assert comparison.compare(turns, turns)["history"]["delta_95pp"] == [0.0, 0.0]


@pytest.mark.parametrize("problem", ["duplicate", "history", "grade", "model"])
def test_invalid_receipts_rejected(monkeypatch, problem):
    rows = comparison.read_rows(CONTROL)
    if problem == "duplicate":
        rows[-1] = rows[0]
    elif problem == "history":
        rows[0]["history_ids"] = ["another-employee"]
    elif problem == "grade":
        rows[0]["correct"] = not rows[0]["correct"]
    else:
        rows[0]["model"] = "wrong-model"
    monkeypatch.setattr(comparison, "read_rows", lambda folder: rows)
    with pytest.raises(ValueError):
        comparison.load_dialogues(CONTROL, "original")
