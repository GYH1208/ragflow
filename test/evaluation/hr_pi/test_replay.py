"""Scoring regression tests. All prompts, references and keys are synthetic."""

from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from test.evaluation.hr_pi.replay import CASES, UNAVAILABLE, check, ds, measure, prepare, trace_calls
from test.evaluation.hr_pi.snapshot import CORPUS, mcp_chunk, python_chunk
from test.evaluation.hr_pi.summarize import pair_rows, percentile


def test_exact_faq_requires_verbatim_text_and_actual_cited_chunk():
    case = CASES[0]
    chunks = [python_chunk(row) for row in CORPUS[:2]]
    refs = {"doc_aggs": [{"doc_id": "doc-card"}], "chunks": chunks}
    assert check(case, case["exact"] + " [ID:0]", refs)
    assert not check(case, case["exact"] + " [ID:1]", refs)
    assert not check(case, "紫藤窗口。 [ID:0]", refs)
    assert not check(case, case["exact"], refs)


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [True, False])
async def test_weak_first_page_can_recover_a_cited_faq_without_streaming_a_guess(monkeypatch, recover):
    from api.db.services import hr_pi_service as pi

    case = next(c for c in CASES if c["id"] == "card-faq")
    requests = []
    queries = []

    async def request(payload):
        requests.append(payload)
        if "review" not in payload:
            return {"turn_id": payload["turn_id"], "action": "retrieval", "question": case["question"]}
        if len(requests) == 2:
            return {"action": "retry", "query": "工牌补办 受理地点"}
        return {"action": "insufficient"}

    @asynccontextmanager
    async def session(headers):
        async def call(name, args):
            assert name == "ragflow_retrieval"
            queries.append(args["question"])
            row = mcp_chunk(CORPUS[0] if recover and len(queries) > 1 else CORPUS[1])
            return {"chunks": [{**row, "similarity": 0.22, "document_metadata": {"private": "hidden"}}]}

        yield call

    monkeypatch.setenv("HR_PI_TENANT_ID", "tenant-synthetic")
    monkeypatch.setenv("HR_PI_DIALOG_ID", "dialog-synthetic")
    monkeypatch.setenv("HR_PI_MODEL", "qwen-synthetic")
    monkeypatch.setattr(pi, "_request_pi", request)
    monkeypatch.setattr(pi, "open_tools", session)
    # Neither an exact FAQ nor an unresolved request should invoke the answer model.
    model = SimpleNamespace(max_length=8192, calls=[])
    with ExitStack() as stack:
        dialog = prepare(stack, model)
        result = await measure(case, "pi", model, dialog, 0)
    assert not result["error"]
    assert queries == [case["question"], "工牌补办 受理地点"]
    assert requests[1]["review"]["evidence"] == [CORPUS[1][-1]]
    assert not requests[1]["history"] and not requests[1]["sources"]
    assert "hidden" not in str(requests[1]) and "doc-archive" not in str(requests[1])
    assert len(requests) == (2 if recover else 3)
    if recover:
        assert result["correct"] and result["docs"] == ["doc-card"]
    else:
        assert "不足以确认" in result["answer"] and not result["docs"]


def test_ambiguity_needs_a_targeted_clarification():
    ambiguous = next(c for c in CASES if c["id"] == "ambiguous")
    assert check(ambiguous, "你想了解哪项业务的办理流程？", {})
    assert not check(ambiguous, ds.DEFAULT_NO_EVIDENCE_RESPONSE, {})
    assert all(not check(ambiguous, message, {}) for message in UNAVAILABLE)
    lodging = next(c for c in CASES if c["id"] == "lodging-personal")
    assert check(lodging, "你的出差目的地是哪个城市？", {})
    assert not check(lodging, "你在哪个城市？限额为270元。", {})


def test_pairs_reject_unmatched_or_duplicate_arms():
    row = {"repeat": 0, "id": "a", "arm": "pi"}
    with pytest.raises(ValueError, match="Incomplete"):
        pair_rows([row])
    with pytest.raises(ValueError, match="Duplicate"):
        pair_rows([row, row])
    assert percentile([1, 1, 1, 2], 0.95) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"error":"invalid_model_decision"}', "invalid_model_decision"),
        (b'{"error":"provider_unavailable"}', "provider_unavailable"),
        (b'{"error":"private upstream message"}', None),
        (b'{"error":["private"]}', None),
        (b"private proxy error", None),
    ],
)
async def test_failed_decision_records_duration_and_only_known_error_codes(monkeypatch, body, expected):
    from api.db.services import hr_pi_service

    async def failed():
        request = httpx.Request("POST", "http://localhost/v1/turns")
        httpx.Response(502, content=body, request=request).raise_for_status()

    monkeypatch.setattr(hr_pi_service, "decide", failed)
    trace = {"pi_attempts": 0}
    with trace_calls("pi", trace), pytest.raises(httpx.HTTPStatusError):
        await hr_pi_service.decide()
    assert trace["pi_http_status"] == 502
    assert trace["pi_elapsed_ms"] >= 0
    assert trace.get("pi_error_code") == expected
    assert "private" not in str(trace)


@pytest.mark.asyncio
async def test_ambiguous_named_file_decision_timeout_never_answers_unselected_versions(monkeypatch):
    from api.db.services import hr_pi_service

    async def expired(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setenv("HR_PI_TENANT_ID", "tenant-synthetic")
    monkeypatch.setenv("HR_PI_DIALOG_ID", "dialog-synthetic")
    monkeypatch.setenv("HR_PI_MODEL", "qwen-synthetic")
    monkeypatch.setattr(hr_pi_service, "decide", expired)

    class StubModel:
        max_length = 8192

        def __init__(self):
            self.calls = []

        async def async_chat(self, system, messages, conf):
            return "交接回执"

        async def async_chat_streamly_delta(self, system, messages, conf):
            yield "应当保存29天。 [ID:0]"

    model = StubModel()
    with ExitStack() as stack:
        dialog = prepare(stack, model)
        case = next(c for c in CASES if c["id"] == "ambiguous-doc")
        result = await measure(case, "pi", model, dialog, 0)
    assert result["trace"]["pi_error"] == "TimeoutError"
    assert result["trace"]["pi_elapsed_ms"] >= 0
    assert result["error"] in {None, "service_error_only"} and result["answer"]
    assert not result["docs"]
    assert all(number not in result["answer"] for number in ("29", "13"))
