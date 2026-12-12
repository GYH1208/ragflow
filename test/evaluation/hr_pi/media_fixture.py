"""Synthetic source documents, chunk index and loopback MCP endpoint for media trials."""

import base64
import hashlib
import json
import os
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from test.evaluation.hr_pi.snapshot import KB

# (chunk, document, displayed filename, evidence, image). No trial labels reach the model.
RECORDS = [
    ("handover", "bamboo", "青竹交接手册.pdf", "青竹交接流程图。先登记后签收，交接回执保存17天。", True),
    ("stamp", "amber", "琥珀用印指南.pdf", "琥珀用印流程图。先填申请，再送琥珀审核岗，盖章后归档。", True),
    ("archive", "blue", "蓝松档案指引.md", "蓝松档案调阅流程图。先登记，再由蓝松档案岗核验。", True),
    ("card", "violet", "紫藤工牌图解.md", "紫藤工牌补办示意图。工牌补办须到紫藤窗口。", True),
    ("receipt", "white", "白桦报销制度.pdf", "白桦报销材料为收据和审批单。此制度只收录文字。", False),
    ("trip", "maple", "红枫出差手册.pdf", "红枫出差订票流程图。先订票，再核销。", True),
    ("meal", "maple", "红枫出差手册.pdf", "红枫误餐补贴流程图。先登记，再复核。", True),
    ("labor", "sun-a", "朝阳手册（人事版）.pdf", "朝阳转岗流程图，人事岗签收。", True),
    ("office", "sun-b", "朝阳手册（行政版）.pdf", "朝阳领用流程图，行政岗签收。", True),
    ("foreign", "fern", "绿蕨借阅手册.pdf", "绿蕨借阅流程图。先申请，再由借阅岗回收。", True),
    ("missing", "iris", "鸢尾领券手册.pdf", "鸢尾领券流程图。先登记，再领券。", True),
    ("mismatch", "plum", "灰梅入职手册.pdf", "灰梅入职流程图。先登记，再领证。", True),
    ("swapped", "pine", "黑松采购手册.pdf", "黑松采购流程图。先询价，再复核。", True),
]
DOCS = {doc: name for _, doc, name, _, _ in RECORDS}
BY_ID = {row[0]: row for row in RECORDS}


@lru_cache
def image_bytes(chunk):
    seed = hashlib.sha256(chunk.encode()).digest()
    img = Image.new("RGB", (400, 128), "white")
    draw = ImageDraw.Draw(img)
    draw.text((12, 9), "SYNTHETIC HR / " + chunk.upper(), fill="black")
    for step, x in enumerate((12, 152, 292), 1):
        draw.rectangle((x, 45, x + 87, 93), fill=tuple(seed[:3]))
        draw.text((x + 8, 62), f"{chunk[:4]} {step}", fill="white")
        if step < 3:
            draw.line((x + 88, 68, x + 138, 68), fill="black", width=2)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@lru_cache
def file_bytes(doc):
    rows = [r for r in RECORDS if r[1] == doc]
    if DOCS[doc].endswith(".md"):
        return ("# " + DOCS[doc] + "\n" + "\n".join(r[3] + "\n![流程图](data:image/png;base64," + base64.b64encode(image_bytes(r[0])).decode() + ")" for r in rows)).encode()
    buf = BytesIO()
    pdf = Canvas(buf, invariant=1)
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    for chunk, _, name, content, has_image in rows:
        pdf.setFont("STSong-Light", 14)
        pdf.drawString(35, 735, name)
        pdf.drawString(35, 710, content)
        if has_image:
            pdf.drawImage(ImageReader(BytesIO(image_bytes(chunk))), 35, 520, width=400, height=128)
        pdf.showPage()
    pdf.save()
    return buf.getvalue()


def index_row(row):
    chunk, doc, name, content, has_image = row
    key = ("otherbucket" if chunk == "foreign" else "imagetemps") + "-" + chunk + ".png"
    return {"id": chunk, "dataset_id": KB, "document_id": doc, "document_name": name, "content": content, "image_id": key if has_image else "", "positions": [[1, 0, 1, 0, 1]]}


def search(query, doc_ids):
    import re

    query = re.sub(r"流程图|流程|示意图|手册|图片|指南|制度|指引|图解", "", query)
    pairs = {query[i : i + 2] for i in range(len(query) - 1)}
    ranked = sorted(((sum(p in row[2] + row[3] for p in pairs), row) for row in RECORDS if not doc_ids or row[1] in doc_ids), key=lambda x: -x[0])
    return [index_row(row) for score, row in ranked if score or doc_ids]


def serve():
    from mcp.server.fastmcp import FastMCP
    from mcp.types import CallToolResult

    from mcp import types

    app = FastMCP("media-test", host="127.0.0.1", port=int(os.environ["HR_PI_EVAL_PORT"]), json_response=True, stateless_http=True, log_level="ERROR")

    @app.tool()
    def search_documents(query: str, dataset_ids: list[str], limit: int = 20) -> str:
        assert dataset_ids == [KB]
        name = query.strip(' 《》"“”').removesuffix(".pdf").removesuffix(".md")
        matches = [{"dataset_id": KB, "document_id": doc, "name": title} for doc, title in DOCS.items() if name in title]
        return json.dumps({"documents": matches[:limit], "total_matches": len(matches)})

    @app.tool()
    def ragflow_retrieval(question: str, dataset_ids: list[str], document_ids: list[str], page_size: int, top_k: int, similarity_threshold: float, vector_similarity_weight: float) -> str:
        assert dataset_ids == [KB]
        assert 1 <= top_k <= 1024
        return json.dumps({"chunks": search(question, document_ids)[:page_size]})

    @app.tool()
    def get_document_chunks(dataset_id: str, document_id: str, page: int = 1, page_size: int = 8, chunk_id: str | None = None) -> str:
        assert dataset_id == KB
        rows = [index_row(r) for r in RECORDS if r[1] == document_id and (not chunk_id or r[0] == chunk_id)]
        return json.dumps({"document": {"document_id": document_id, "name": DOCS[document_id]}, "chunks": rows[(page - 1) * page_size : page * page_size]})

    @app.tool()
    def get_chunk_image(dataset_id: str, document_id: str, chunk_id: str) -> CallToolResult:
        row = BY_ID[chunk_id]
        assert dataset_id == KB and document_id == row[1] and row[4]
        metadata = {"dataset_id": dataset_id, "document_id": "wrong-doc" if chunk_id == "mismatch" else document_id, "chunk_id": chunk_id}
        return CallToolResult(
            content=[
                types.TextContent(type="text", text=json.dumps(metadata)),
                types.ImageContent(type="image", mimeType="image/png", data=base64.b64encode(image_bytes(chunk_id)).decode()),
            ]
        )

    app.run(transport="streamable-http")


if __name__ == "__main__":
    serve()
