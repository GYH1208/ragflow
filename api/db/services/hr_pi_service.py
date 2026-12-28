"""Turn-scoped integration for the single opt-in HR assistant."""

import asyncio
import logging
import os
import re
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from itsdangerous import BadData, URLSafeSerializer

from api.db.services.hr_pi_tools import MAX_TURN_SECONDS, TOOLS, execute_tools, open_tools
from rag.prompts.multiturn import select_active_messages, select_refinement_messages

logger = logging.getLogger(__name__)

PI_HISTORY_TOKEN_BUDGET = 4096
PI_MESSAGE_MAX_CHARS = 8192


def is_target(dialog):
    tenant = os.getenv("HR_PI_TENANT_ID")
    target = os.getenv("HR_PI_DIALOG_ID")
    return bool(tenant and target and tenant == getattr(dialog, "tenant_id", None) and target == getattr(dialog, "id", None))


def enabled(dialog):
    return os.getenv("HR_PI_ENABLED") == "1" and is_target(dialog)


def actor_messages(messages, sender_id):
    if not sender_id:
        return []
    owned = {m["id"] for m in messages if m.get("role") == "user" and m.get("sender_id") == sender_id and m.get("id")}
    return [
        m for m in messages if (m.get("role") == "user" and m.get("sender_id") == sender_id) or (m.get("role") == "assistant" and m.get("id") in owned and m.get("sender_id", sender_id) == sender_id)
    ]


@dataclass
class PiHistory:
    chunks: list = field(default_factory=list)
    export: dict | None = None
    document: dict | None = None

    @classmethod
    def from_conversation(cls, messages, references):
        active = select_active_messages(messages)
        assistants = {m.get("id"): m for m in active if m.get("role") == "assistant" and m.get("id")}
        # References are stored by turn, not by position in the group's transcript.
        by_id = {r["message_id"]: r for r in references or [] if isinstance(r, dict) and r.get("message_id") in assistants}
        valid = [by_id[mid] for mid in assistants if mid in by_id]
        selected = []
        for ref in reversed(valid[-4:]):
            rows = ref.get("chunks") or []
            used = set(ref.get("used_chunk_ids") or [])
            markers = re.findall(r"\[ID:(\d+)\]", str(assistants[ref["message_id"]].get("content", "")))
            used.update(rows[i].get("id") for i in map(int, markers) if i < len(rows))
            if not used and len(rows) == 1:
                used.add(rows[0].get("id"))
            for row in rows:
                if row.get("id") in used and all(row.get(k) for k in ("id", "document_id", "dataset_id")) and row not in selected:
                    selected.append(row)
        export = next((r["pi_export"] for r in reversed(valid) if isinstance(r.get("pi_export"), dict)), None)
        document = next((r["pi_document"] for r in reversed(valid) if isinstance(r.get("pi_document"), dict)), None)
        if document and not any(c.get("document_id") == document.get("document_id") for c in selected):
            selected.append({**document, "id": "", "content": "", "image_id": ""})
        return cls(selected[:8], export, document)

    @staticmethod
    def confirmed_prefix(submitted, stored):
        def turns(items):
            started = False
            for item in items:
                role = item.get("role")
                if role == "user":
                    started = True
                if started and role in ("user", "assistant"):
                    yield item

        matched = []
        for incoming, saved in zip(turns(submitted), turns(stored)):
            if any(incoming.get(k) != saved.get(k) for k in ("role", "id", "content")):
                break
            matched.append(saved)
        return matched

    def scoped(self, kb_ids, doc_ids=None):
        chunks = [c for c in self.chunks if c["dataset_id"] in kb_ids and (doc_ids is None or c["document_id"] in doc_ids)]
        export = self.export if self.export and self.export.get("dataset_id") in kb_ids and doc_ids is None else None
        doc = self.document
        if doc and (doc.get("dataset_id") not in kb_ids or (doc_ids is not None and doc.get("document_id") not in doc_ids)):
            doc = None
        return PiHistory(chunks, export, doc)


@dataclass(frozen=True)
class Access:
    allowed: frozenset | None = None
    headers: dict | None = field(default=None, repr=False)
    api_caller: bool = False

    @classmethod
    def current(cls):
        from quart import g, has_request_context, request

        if not has_request_context():
            return cls()
        ctx = getattr(g, "api_key_context", None)
        if ctx:
            return cls(ctx.allowed_dataset_ids, {"Authorization": "Bearer " + ctx.token}, True)
        employee = getattr(g, "workbuddy_context", None)
        if employee:
            return cls(frozenset(employee.allowed_dataset_ids), {"x-oneid-access-token": request.headers["x-oneid-access-token"]}, True)
        return cls()


def combined_doc_ids(request_docs, message_docs):
    """An empty client attachment list means no additional selection."""
    scopes = []
    for docs in (request_docs, message_docs):
        values = docs.split(",") if isinstance(docs, str) else docs
        if values:
            if not isinstance(values, (list, tuple)) or any(not isinstance(v, str) for v in values):
                raise ValueError("Invalid document selection")
            scopes.append(set(values))
    return sorted(set.intersection(*scopes)) if scopes else None


def seconds_budget():
    # The Pi decision and all subsequent MCP calls share a single deadline.
    return max(0.1, min(MAX_TURN_SECONDS, float(os.getenv("HR_PI_TIMEOUT_SECONDS", str(MAX_TURN_SECONDS)))))


async def _request_pi(payload):
    secret = os.environ["HR_PI_SECRET"]
    url = os.environ.get("HR_PI_URL", "http://127.0.0.1:17943")
    parsed = urlsplit(url)
    if not secret or parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("Invalid local Pi service configuration")
    async with httpx.AsyncClient(timeout=seconds_budget(), trust_env=False, follow_redirects=False) as client:
        response = await client.post(url.rstrip("/") + "/v1/turns", json=payload, headers={"Authorization": "Bearer " + secret})
        response.raise_for_status()
        decision = response.json()
    if not isinstance(decision, dict) or decision.get("turn_id") != payload["turn_id"]:
        raise ValueError("Invalid Pi response")
    return decision


def _decision_history(messages):
    # Count the current question against the budget, but send it separately.
    recent = select_refinement_messages(select_active_messages(messages), token_budget=PI_HISTORY_TOKEN_BUDGET)[:-1]
    # The Pi protocol also limits individual messages. Keep a contiguous suffix
    # so an oversized answer cannot invalidate the request or bridge two topics.
    for index in reversed(range(len(recent))):
        if len(recent[index]["content"]) > PI_MESSAGE_MAX_CHARS:
            return recent[index + 1 :]
    return recent


async def decide(messages, question, history, datasets):
    started = asyncio.get_running_loop().time()
    turn_id = uuid.uuid4().hex
    recent = _decision_history(messages)
    sources = [
        {"dataset_id": c["dataset_id"], "document_id": c["document_id"], "chunk_id": c["id"], "document_name": c.get("document_name") or "", "has_image": bool(c.get("image_id"))}
        for c in history.chunks
    ]
    explicit_export = bool(re.search(r"导出|下载.{0,10}(目录|清单)|export", question, re.IGNORECASE))
    payload = {
        "turn_id": turn_id,
        "question": question,
        "history": recent,
        "sources": sources,
        "tools": list(TOOLS),
        "datasets": [{"dataset_id": k, "name": v} for k, v in datasets.items()],
        "previous_export": history.export,
        "export_requested": explicit_export or bool(history.export),
    }
    decision = await _request_pi(payload)
    if decision.get("action") not in {*TOOLS[1:], "retrieval", "clarify"}:
        raise ValueError("Invalid Pi decision")
    if not isinstance(decision.get("question"), str) or not 0 < len(decision["question"].strip()) <= PI_MESSAGE_MAX_CHARS:
        raise ValueError("Invalid Pi question")
    if decision["action"] == "export_document_catalog" and not explicit_export and not (history.export and decision.get("export_id") == history.export.get("export_id")):
        return {"action": "clarify", "question": "你需要导出完整文档目录吗？"}
    # A self-contained attendance deadline should not inherit an overtime form
    # from the previous exchange. Remove the stale search hints together.
    if (
        decision["action"] == "retrieval"
        and "加班" in decision["question"]
        and "加班" not in question
        and re.fullmatch(r"(?:漏打卡|缺卡|补签|补卡)(?:申请)?(?:最晚|最迟|可以|能)?(?:可以|能)?补?(?:几天|多少天)(?:内)?(?:补签|补卡)?[？?]?", question.strip())
        and any("加班" in m["content"] for m in recent)
    ):
        decision = {"action": "retrieval", "turn_id": decision["turn_id"], "question": question}
    logger.info("HR Pi decision turn=%s action=%s elapsed_ms=%.1f", turn_id, decision["action"], (asyncio.get_running_loop().time() - started) * 1000)
    return decision


async def review_evidence(question, excerpts, attempted, remaining):
    # Deliberately omit history, row identifiers, metadata and the credential used by MCP.
    started = asyncio.get_running_loop().time()
    # Mark positions on the wire only. Keep the original excerpts, stored chunks and citation IDs intact.
    limit = min(600, 7200 // max(1, len(excerpts)))
    numbered = [f"【片段下标 {i}】{text}"[:limit] for i, text in enumerate(excerpts)]
    plan = await _request_pi(
        {
            "turn_id": uuid.uuid4().hex,
            "question": question,
            "history": [],
            "sources": [],
            "tools": ["ragflow_retrieval", "search_documents", "get_document_chunks"],
            "review": {"evidence": numbered, "attempted": [q[:512] for q in attempted], "remaining": remaining},
        }
    )
    if plan.get("action") not in {"supported", "retry", "document", "insufficient"}:
        raise ValueError("Invalid Pi review")
    logger.info("HR Pi evidence review action=%s remaining=%d elapsed_ms=%.1f", plan["action"], remaining, (asyncio.get_running_loop().time() - started) * 1000)
    return plan


async def fetch(decision, dialog, doc_ids, history, query, datasets, access, deadline, exact_match=None):
    started = asyncio.get_running_loop().time()
    # The exact-only fallback after an unavailable Pi has no validated turn ID.
    review = review_evidence if decision.get("turn_id") else None
    async with asyncio.timeout_at(deadline), open_tools(access.headers) as call:
        result = await execute_tools(call, decision, dialog, doc_ids, history, query=query, datasets=datasets, review=review, exact_match=exact_match)
    logger.info("HR Pi tools turn=%s action=%s chunks=%d elapsed_ms=%.1f", decision.get("turn_id", ""), decision["action"], len(result.chunks), (asyncio.get_running_loop().time() - started) * 1000)
    return result


def embedded_token(secret, tenant, dialog, session_id):
    return "pi1." + URLSafeSerializer(secret, salt="hr-pi-iframe").dumps([tenant, dialog, session_id])


def embedded_session(secret, tenant, dialog, token):
    if not isinstance(token, str) or not token.startswith("pi1."):
        raise BadData("Missing embedded session capability")
    data = URLSafeSerializer(secret, salt="hr-pi-iframe").loads(token[4:])
    if not isinstance(data, list) or len(data) != 3 or data[:2] != [tenant, dialog] or not isinstance(data[2], str):
        raise BadData("Invalid embedded session capability")
    return data[2]


def reply_events(answer, stream):
    if stream:
        yield {"answer": answer, "reference": {}, "audio_binary": None, "final": False}
    yield {"answer": answer, "reference": {}, "audio_binary": None, "final": True}


def has_metadata_filter(config):
    config = config or {}
    method = config.get("method")
    return method == "auto" or (method == "semi_auto" and bool(config.get("semi_auto"))) or (method == "manual" and bool(config.get("manual")))
