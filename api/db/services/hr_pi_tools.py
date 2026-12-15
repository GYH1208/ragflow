"""Execute Pi's selected action against RAGFlow MCP with server-owned scope."""

import json
import os
import re
import unicodedata
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from itertools import zip_longest

import httpx

MAX_TURN_SECONDS = 60.0
MAX_TOOL_CALLS = 3
WEAK_SIMILARITY = 0.40
WEAK_RERANK_SCORE = 0.60
ORDERING = re.compile(r"订餐|订饭|点餐|预订餐食")
ALLOWANCE = re.compile(r"误餐补贴|餐补|用餐补助")
TOOLS = ("ragflow_retrieval", "search_documents", "get_document_chunks", "get_chunk_image", "list_knowledge_bases", "list_documents", "export_document_catalog")


@dataclass
class ToolResult:
    chunks: list = field(default_factory=list)
    answer: str = ""
    image: bool = False
    export: dict | None = None
    document: dict | None = None


@asynccontextmanager
async def open_tools(headers=None):
    from mcp.client.streamable_http import streamable_http_client

    from mcp import ClientSession

    employee_url = os.getenv("HR_PI_WORKBUDDY_MCP_URL") if headers and "x-oneid-access-token" in headers else None
    url = employee_url or os.environ["HR_PI_MCP_URL"]
    headers = headers or {"Authorization": "Bearer " + os.environ["HR_PI_MCP_TOKEN"]}
    # The enclosing turn deadline includes setup and all tool calls. Avoid a shorter idle timeout.
    async with (
        httpx.AsyncClient(headers=headers, trust_env=False, follow_redirects=False, timeout=MAX_TURN_SECONDS) as client,
        streamable_http_client(url, http_client=client) as (reader, writer, _),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        available = {tool.name for tool in (await session.list_tools()).tools}
        calls = 0

        async def call(name, args):
            nonlocal calls
            if calls >= MAX_TOOL_CALLS or name not in TOOLS or name not in available:
                raise ValueError("Unavailable MCP tool or tool budget exhausted")
            calls += 1
            result = await session.call_tool(name, args)
            if result.isError or not result.content or result.content[0].type != "text":
                raise ValueError("MCP tool failed")
            if name == "get_chunk_image" and not any(b.type == "image" and b.data for b in result.content):
                raise ValueError("MCP image missing")
            value = json.loads(result.content[0].text)
            if not isinstance(value, dict):
                raise TypeError("Invalid MCP result")
            return value

        yield call


def normalize_chunks(rows, kb_ids, doc_ids, document=None):
    """Validate actual tool output before using it as evidence or delivering media."""
    from rag.nlp import rag_tokenizer

    out, seen = [], set()
    for row in rows:
        kb = row.get("dataset_id")
        if isinstance(kb, list) and len(kb) == 1:
            kb = kb[0]
        if not isinstance(kb, str) or kb not in kb_ids:
            continue
        doc = row.get("document_id")
        chunk = row.get("id")
        content = row.get("content")
        if row.get("available") in (False, 0) or (doc_ids is not None and doc not in doc_ids) or not doc or not chunk or not isinstance(content, str) or (kb, doc, chunk) in seen:
            continue
        seen.add((kb, doc, chunk))
        title = row.get("document_keyword") or row.get("document_name") or (document or {}).get("name", "")
        out.append(
            {
                "chunk_id": chunk,
                "kb_id": kb,
                "doc_id": doc,
                "docnm_kwd": title,
                "content_with_weight": content,
                "content_ltks": row.get("content_ltks") or rag_tokenizer.tokenize(content),
                "img_id": row.get("image_id") or row.get("img_id", ""),
                "positions": row.get("positions", []),
                "vector": row.get("vector") or [],
                "similarity": row.get("similarity", 0.0),
                "vector_similarity": row.get("vector_similarity", 0.0),
                "term_similarity": row.get("term_similarity", 0.0),
            }
        )
    return out


def _needs_review(question, chunks, reranked):
    if not chunks:
        return True
    # Similarity is a hint to ask Pi, never a reason to discard a source by itself.
    best = chunks[0]
    # RAGFlow exposes the reranker score in vector_similarity only when reranking is enabled.
    if 0 < (best["similarity"] or 0) < WEAK_SIMILARITY and not (reranked and (best["vector_similarity"] or 0) >= WEAK_RERANK_SCORE):
        return True

    # Unscored and high-scoring results can still be about the wrong business.
    def terms(text):
        text = text.casefold()
        return set(re.findall(r"(?=([\u3400-\u9fff]{2}))", text)) | set(re.findall(r"[a-z0-9]{2,}", text))

    requested = terms(question)
    return bool(requested) and all(requested.isdisjoint(terms(c["content_with_weight"][:2000])) for c in chunks[:3])


def _query_key(text):
    return re.sub(r"\W+", "", unicodedata.normalize("NFKC", text).casefold())


def _merge_evidence(new, previous):
    # Interleave so that complementary evidence from the first page remains selectable.
    unique = {}
    for pair in zip_longest(new, previous):
        for row in pair:
            if row and row["content_with_weight"].strip():
                unique.setdefault((row["kb_id"], row["doc_id"], row["chunk_id"]), row)
    return list(unique.values())


async def _find_document(call, filename, kb_ids, doc_ids, *, suggest_titles=None):
    found = await call("search_documents", {"query": filename, "dataset_ids": kb_ids, "limit": 20})
    docs = [d for d in found["documents"] if d["dataset_id"] in kb_ids and (doc_ids is None or d["document_id"] in doc_ids)]
    truncated = found.get("query_info", {}).get("scan_truncated") or found.get("total_matches", len(docs)) > len(found["documents"])
    if not truncated and not found["documents"] and suggest_titles:
        # A description can match the contents even when it isn't the title. Never bind a guessed document.
        rows = await suggest_titles(doc_ids, filename)
        names = list(dict.fromkeys(row["docnm_kwd"] for row in rows if row["docnm_kwd"]))[:3]
        if names:
            return None, "未找到同名文件。请确认是否要查" + "、".join(f"《{name}》" for name in names) + "？"
    if len(docs) != 1 or truncated:
        return None, "找到多份可能的文件，请补充完整文件名或知识库名称。" if docs else "未找到这份文件，请确认文件名。"
    return docs[0], ""


async def _review_retrieval(question, chunks, attempted, *, review, exact_match, retry, read_document, unranked):
    missing = ToolResult(answer="当前资料不足以确认这一点，请补充具体办理事项、条件或文件名。")
    remaining = MAX_TOOL_CALLS - len(attempted)
    supplemented = False
    chunks = [row for row in chunks if row["content_with_weight"].strip()]
    while True:
        if chunks and exact_match and exact_match(chunks):
            return ToolResult(chunks=chunks)
        if not chunks and not remaining:
            return missing
        # Compare two pages after a retry without doubling the excerpt budget.
        candidates = chunks[: 24 if supplemented else 12]
        limit = min(600, 7200 // max(1, len(candidates)))
        excerpts = [r["content_with_weight"].strip()[:limit] for r in candidates]
        plan = await review(question, excerpts, attempted.copy(), remaining)
        action = plan.get("action")
        if action == "supported":
            indices = plan.get("indices")
            if not isinstance(indices, list) or not indices or any(type(i) is not int or not 0 <= i < len(candidates) for i in indices):
                return missing
            # A sufficient first page may have complementary conditions outside the selected excerpts.
            return ToolResult(chunks=[candidates[i] for i in dict.fromkeys(indices)] if supplemented else chunks)
        if action == "retry" and remaining:
            query = plan.get("query")
            if not isinstance(query, str) or len(query) > 256 or not _query_key(query) or _query_key(query) in {_query_key(q) for q in attempted}:
                return missing
            new = await retry(query.strip())
            remaining -= 1
        elif action == "insufficient" and remaining and not supplemented and _query_key(question) not in {_query_key(q) for q in attempted}:
            # Expanded keywords may have pulled the first page off topic. Recheck the original question in scope.
            new = await retry(question)
            remaining -= 1
        elif action == "insufficient" and supplemented and remaining == 1 and unranked:
            # A reranker can suppress a relevant clause. Try the standalone question once without it.
            new = await unranked()
            remaining -= 1
        elif action == "document" and remaining >= 2:
            filename = plan.get("filename")
            if not isinstance(filename, str) or not filename.strip() or len(filename) > 128 or filename not in question:
                return missing
            document = await read_document(filename)
            if document.answer:
                return document
            new = document.chunks
            remaining -= 2
        else:
            return missing
        supplemented = True
        chunks = _merge_evidence(new, candidates)


async def execute_tools(call, decision, dialog, doc_ids, history, *, query="", datasets=None, review=None, exact_match=None):
    action = decision["action"]
    kb_ids = list(dialog.kb_ids or [])
    if not kb_ids or doc_ids == []:
        return ToolResult(answer="在本次指定的资料中没有找到依据。")
    page = max(1, min(int(decision.get("page") or 1), 10000))
    datasets = datasets or {}
    directory = action in ("list_knowledge_bases", "list_documents", "export_document_catalog")
    if directory and doc_ids is not None:
        return ToolResult(answer="本轮已限定到指定文档，无法展示整库目录。")

    idx = decision.get("source_index")
    source = history.chunks[idx] if type(idx) is int and 0 <= idx < len(history.chunks) else None
    if source and (source["dataset_id"] not in kb_ids or (doc_ids is not None and source["document_id"] not in doc_ids)):
        source = None

    attempted = []

    def filter_topic(rows):
        if action == "retrieval" and ORDERING.search(decision["question"]) and not ALLOWANCE.search(decision["question"]):
            # Meal allowance clauses alone do not establish how to order a meal.
            return [r for r in rows if not ALLOWANCE.search(r["content_with_weight"]) or ORDERING.search(r["content_with_weight"])]
        return rows

    async def retrieve(target_docs, search_text=None, *, target_kbs=None, rerank=True):
        scope = target_kbs or kb_ids
        args = {
            "question": search_text or query or decision["question"],
            "dataset_ids": scope,
            "document_ids": target_docs or [],
            "page_size": min(50, max(1, dialog.top_n)),
            # The MCP retrieval schema accepts 1..1024, while an assistant can request more.
            "top_k": min(1024, max(1, dialog.top_k)),
            "similarity_threshold": dialog.similarity_threshold,
            "vector_similarity_weight": dialog.vector_similarity_weight,
        }
        if rerank and dialog.rerank_id:
            args["rerank_id"] = dialog.rerank_id
        attempted.append(args["question"])
        payload = await call("ragflow_retrieval", args)
        return filter_topic(normalize_chunks(payload["chunks"], scope, target_docs))

    if action == "retrieval":
        question = decision["question"]
        chunks = await retrieve(doc_ids)
        # A selected source is a search hint only. Answers still require fresh, in-scope MCP evidence.
        title = (source.get("document_name") or "").strip()[:512] if source else ""
        if not chunks and title:
            chunks = await retrieve([source["document_id"]], f"{title} {question}", target_kbs=[source["dataset_id"]])
        elif not chunks and query and query != question:
            chunks = await retrieve(doc_ids, question)
        if review and _needs_review(question, chunks, dialog.rerank_id):

            async def read_document(filename):
                doc, error = await _find_document(call, filename, kb_ids, doc_ids)
                if not doc:
                    return ToolResult(answer=error)
                kb, doc_id = doc["dataset_id"], doc["document_id"]
                data = await call("get_document_chunks", {"dataset_id": kb, "document_id": doc_id, "page": 1, "page_size": 8})
                if data["document"]["document_id"] != doc_id or data["document"].get("dataset_id", kb) != kb:
                    raise ValueError("Document source mismatch")
                return ToolResult(chunks=filter_topic(normalize_chunks(data["chunks"], [kb], [doc_id], data["document"])))

            return await _review_retrieval(
                question,
                chunks,
                attempted,
                review=review,
                exact_match=exact_match,
                retry=lambda text: retrieve(doc_ids, text),
                read_document=read_document,
                unranked=(lambda: retrieve(doc_ids, question, rerank=False)) if dialog.rerank_id else None,
            )
        return ToolResult(chunks=chunks)
    if action == "list_knowledge_bases":
        data = await call(action, {"page": page, "page_size": 50})
        names = [d["name"] for d in data["knowledge_bases"] if d["dataset_id"] in kb_ids]
        more = "，可继续翻页" if data.get("pagination", {}).get("has_more") else ""
        return ToolResult(answer=f"知识库目录（第 {page} 页{more}）\n" + ("\n".join(names) or "本页没有匹配的知识库。"))
    if directory:
        kb = decision.get("dataset_id") or (kb_ids[0] if len(kb_ids) == 1 else None)
        if kb not in kb_ids:
            return ToolResult(answer="请指定要查看哪个知识库：" + "、".join(datasets.get(k, k) for k in kb_ids))
        if action == "list_documents":
            data = await call(action, {"dataset_id": kb, "page": page, "page_size": 10})
            names = [d["name"] for d in data["documents"] if d["dataset_id"] == kb]
            more = "，还有下一页" if data.get("pagination", {}).get("has_more") else ""
            return ToolResult(answer=f"文档目录（第 {page} 页{more}）\n" + ("\n".join(names) or "本页没有文档。"))
        args = {"dataset_id": kb}
        if decision.get("export_id"):
            if history.export != {"dataset_id": kb, "export_id": decision["export_id"]}:
                return ToolResult(answer="本次会话没有对应的目录导出任务。")
            args["export_id"] = decision["export_id"]
        data = await call(action, args)
        if data.get("dataset_id") != kb or not data.get("export_id") or ("export_id" in args and data["export_id"] != args["export_id"]):
            raise ValueError("Export source mismatch")
        export = {"dataset_id": kb, "export_id": data["export_id"]}
        if data["status"] == "ready" and data.get("download_url"):
            return ToolResult(answer="目录已生成：" + data["download_url"], export=export)
        if data["status"] == "processing":
            return ToolResult(answer="目录正在生成，可在本会话询问导出进度。", export=export)
        return ToolResult(answer="目录导出失败，请重新发起。")

    filename = (decision.get("filename") or "").strip()
    if source and not filename:
        doc = {"dataset_id": source["dataset_id"], "document_id": source["document_id"], "name": source.get("document_name", "")}
    elif filename:
        doc, error = await _find_document(call, filename, kb_ids, doc_ids, suggest_titles=retrieve if action == "search_documents" else None)
        if not doc:
            return ToolResult(answer=error)
    else:
        return ToolResult(answer="请告诉我需要查看的文件名或章节。")

    ids = [doc["document_id"]]
    handle = {"dataset_id": doc["dataset_id"], "document_id": ids[0], "document_name": doc["name"], "page": page}
    if action == "search_documents":
        return ToolResult(answer=f"找到了《{doc['name']}》。", document=handle)
    if action == "get_chunk_image":
        terms = image_topic_terms(decision["question"], doc["name"])
        if source and not filename and source.get("image_id") and not terms:
            # An earlier reference points to a chunk. Refresh the current image binding before delivery.
            data = await call("get_document_chunks", {"dataset_id": doc["dataset_id"], "document_id": ids[0], "chunk_id": source["id"]})
            images = [c for c in normalize_chunks(data["chunks"], [doc["dataset_id"]], ids, data["document"]) if c["chunk_id"] == source["id"] and c["img_id"]]
        else:
            images = [chunk for chunk in await retrieve(ids) if chunk["img_id"] and all(t in chunk["content_with_weight"].casefold() for t in terms)]
        if len(images) != 1:
            return ToolResult(answer="请补充章节或图名，以便定位对应图片。", document=handle)
        img = images[0]
        args = {"dataset_id": img["kb_id"], "document_id": img["doc_id"], "chunk_id": img["chunk_id"]}
        meta = await call(action, args)
        if any(meta.get(k) != v for k, v in args.items()):
            raise ValueError("Image source mismatch")
        return ToolResult(chunks=[img], answer=f"图片来自《{img['docnm_kwd']}》。 [ID:0]", image=True, document=handle)

    # MCP pages are pages of chunks, independent of physical PDF page numbers.
    physical = re.search(r"第\s*(\d+)\s*页", decision["question"])
    if physical:
        pdf_page = int(physical[1])
        found = await retrieve(ids)
        selected = [c for c in found if any(isinstance(pos, (list, tuple)) and pos and pos[0] == pdf_page for pos in c["positions"])]
        return ToolResult(chunks=selected, answer="" if selected else f"未定位到文件第 {pdf_page} 页的原文，请补充章节或关键词。", document=handle)
    if "下一页" in decision["question"] and history.document and history.document.get("document_id") == ids[0]:
        page = min(history.document.get("page", 1) + 1, 10000)
        handle["page"] = page
    data = await call("get_document_chunks", {"dataset_id": doc["dataset_id"], "document_id": ids[0], "page": page, "page_size": 8})
    if data["document"]["document_id"] != ids[0]:
        raise ValueError("Document source mismatch")
    return ToolResult(chunks=normalize_chunks(data["chunks"], [doc["dataset_id"]], ids, data["document"]), document=handle)


def image_topic_terms(question, filename):
    """Only deliver a picture when its chunk supports the requested topic."""
    from rag.nlp import rag_tokenizer

    text = question.casefold().replace(filename.casefold(), "") if filename else question.casefold()
    text = re.sub(
        r"刚才|刚刚|之前|上面|上述|上次|这张|那张|这份|那份|这段|那段|给我|发我|发送|请|把|给|发|看一下|查看|看看|里的|中的|里面|流程图|示意图|原图|图片|配图|截图|流程|手册|文档|对应|相关|一下|关于|操作|的|中|图",
        " ",
        text,
    )
    return [t for t in rag_tokenizer.tokenize(text).split() if re.search(r"[a-z0-9\u4e00-\u9fff]", t)]
