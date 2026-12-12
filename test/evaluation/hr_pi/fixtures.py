"""Loopback-only MCP and OpenAI-compatible fixtures for the synthetic replay."""

import json
import os
import re

from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

from test.evaluation.hr_pi.snapshot import CORPUS, KB, mcp_chunk, rows

mcp = FastMCP("synthetic-hr", host="127.0.0.1", port=int(os.environ.get("HR_PI_EVAL_PORT", "17944")), json_response=True, stateless_http=True, log_level="ERROR")


@mcp.tool()
def ragflow_retrieval(question: str, dataset_ids: list[str], document_ids: list[str], page_size: int, top_k: int, similarity_threshold: float, vector_similarity_weight: float) -> str:
    assert dataset_ids == [KB]
    assert 1 <= top_k <= 1024
    found = [mcp_chunk(r) for r in rows(question, document_ids)[:page_size]]
    return json.dumps({"chunks": found, "pagination": {"total_chunks": len(found)}}, ensure_ascii=False)


@mcp.tool()
def search_documents(query: str, dataset_ids: list[str], limit: int = 20) -> str:
    assert dataset_ids == [KB]
    name = query.strip("《》").removesuffix(".pdf")
    docs = [{"dataset_id": KB, "document_id": "doc-" + key, "name": title} for key, title, _, _ in CORPUS if name in title]
    return json.dumps({"documents": docs[:limit], "total_matches": len(docs), "query_info": {"scan_truncated": False}}, ensure_ascii=False)


@mcp.tool()
def get_document_chunks(dataset_id: str, document_id: str, page: int = 1, page_size: int = 8) -> str:
    assert dataset_id == KB
    row = next(r for r in CORPUS if "doc-" + r[0] == document_id)
    found = [mcp_chunk(row)] if page == 1 else []
    return json.dumps({"document": {"document_id": document_id, "name": row[1]}, "chunks": found, "pagination": {"total_chunks": 1}}, ensure_ascii=False)


def fixed_reply(messages):
    """Canned transport behavior. Labels are never read by this provider."""
    system = messages[0]["content"]
    content = messages[-1]["content"]
    if isinstance(content, list):
        content = "".join(part["text"] for part in content)
    if "Output JSON only." == content:
        return json.dumps({"action": "use_original", "standalone_question": "", "confidence": 1.0, "unresolved_references": [], "clarification_question": ""})
    if "Output:" == content.strip():
        return system.split("## Text Content")[-1].strip()
    if content.startswith("{"):
        turn = json.loads(content)
        question = turn["question"]
        if "evidence" in turn:
            matches = {row[3] for row in rows(question)}
            indices = [i for i, excerpt in enumerate(turn["evidence"]) if excerpt in matches]
            return json.dumps({"action": "supported", "indices": indices} if indices else {"action": "insufficient"})
        document = re.search(r"《([^》]+)》", question)
        if document:
            return json.dumps({"action": "get_document_chunks", "filename": document[1], "question": question}, ensure_ascii=False)
        if question.startswith(("这个", "那谁")) and not (turn.get("last_turn") or turn.get("history")):
            return json.dumps({"action": "clarify", "question": "你想了解哪项业务？"}, ensure_ascii=False)
        return json.dumps({"action": "retrieval", "question": question}, ensure_ascii=False)
    blocks = re.findall(r"└── Content:\n([^\n]+)", system)
    return (blocks[0] + " [ID:0]") if blocks else "没有找到依据。"


@mcp.custom_route("/v1/chat/completions", methods=["POST"])
async def inference(request: Request):
    body = await request.json()
    content = fixed_reply(body["messages"])
    base = {"id": "fixture-1", "model": body["model"], "created": 1}
    if body.get("stream"):

        def events():
            for delta, reason in [({"role": "assistant", "content": content}, None), ({}, "stop")]:
                yield "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")
    return JSONResponse(
        {
            **base,
            "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
