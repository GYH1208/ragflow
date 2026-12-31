"""Both retrieval paths must keep the model score separate from the ranking score."""

from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("workbuddy", [False, True], ids=["standard", "workbuddy"])
def test_parent_averages_each_score_and_sorts_by_combined_similarity(monkeypatch, workbuddy):
    from api.apps.services.workbuddy_read_service import expand_workbuddy_parents
    from common import settings
    from rag.nlp.search import Dealer

    binding = {"kb_id": "kb", "doc_id": "doc"}
    parent = {**binding, "content_with_weight": "full text"}
    store = SimpleNamespace(get=lambda *args: parent)
    child = {**binding, "mom_id": "parent", "content_ltks": "text"}
    standalone = {**binding, "chunk_id": "standalone", "similarity": 0.38, "vector_similarity": 0.2}
    chunks = [
        {**child, "chunk_id": "a", "similarity": 0.41, "vector_similarity": 0.9, "term_similarity": 0.2},
        standalone,
        {**child, "chunk_id": "b", "similarity": 0.28, "vector_similarity": 0.7, "term_similarity": 0.1},
    ]
    if workbuddy:
        monkeypatch.setattr(settings, "docStoreConn", store)
        result = expand_workbuddy_parents({"kb": SimpleNamespace(tenant_id="owner")}, chunks)
    else:
        result = Dealer(store).retrieval_by_children(chunks, ["owner"])

    assert [row["chunk_id"] for row in result] == ["standalone", "parent"]
    merged = result[1]
    assert (merged["similarity"], merged["vector_similarity"], merged["term_similarity"]) == pytest.approx((0.345, 0.8, 0.15))
