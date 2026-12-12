"""Fictional HR documents and the same keyword index for both transports."""

KB = "kb-synthetic"
CORPUS = [
    ("card", "紫藤工牌FAQ.csv", ("工牌", "紫藤"), "问题：补办工牌交给哪个窗口？；回答：请到紫藤窗口补办工牌。"),
    ("archive", "蓝松档案FAQ.csv", ("档案", "蓝松"), "问题：档案调阅联系谁？；回答：请联系蓝松档案岗。"),
    ("bamboo", "青竹交接手册.pdf", ("青竹", "交接", "回执"), "《青竹交接手册》规定，交接回执必须保存17天。"),
    ("dawn-admin", "晨光手册（行政版）.pdf", ("晨光", "交接", "回执", "行政版"), "《晨光手册（行政版）》规定，交接回执必须保存29天。"),
    ("dawn-tech", "晨光手册（研发版）.pdf", ("晨光", "交接", "回执", "研发版"), "《晨光手册（研发版）》规定，交接回执必须保存13天。"),
    ("license", "营业执照借用办法.pdf", ("营业执照", "执照", "琥珀"), "借用营业执照由琥珀审批岗签字。"),
    ("lodging", "住宿报销办法.pdf", ("出差", "城市", "住宿"), "出差住宿报销标准按城市分档，甲类城市每晚410元，乙类城市每晚270元。"),
]


def rows(query, doc_ids=None):
    ranked = [(sum(word in query for word in row[2]), row) for row in CORPUS if not doc_ids or "doc-" + row[0] in doc_ids]
    return [row for score, row in sorted(ranked, key=lambda item: -item[0]) if score]


def mcp_chunk(row):
    key, name, _, content = row
    return {"id": key, "dataset_id": KB, "document_id": "doc-" + key, "document_name": name, "content": content, "positions": []}


def python_chunk(row):
    key, name, _, content = row
    return {"chunk_id": key, "kb_id": KB, "doc_id": "doc-" + key, "docnm_kwd": name, "content_with_weight": content, "content_ltks": content, "vector": [1.0], "positions": []}


class Retriever:
    def __init__(self):
        self.queries = []

    async def retrieval(self, question, *args, doc_ids=None, **kwargs):
        self.queries.append(question)
        chunks = [python_chunk(row) for row in rows(question, doc_ids)]
        return {"chunks": chunks, "doc_aggs": [{"doc_id": ck["doc_id"], "doc_name": ck["docnm_kwd"], "count": 1} for ck in chunks], "total": len(chunks)}

    async def retrieval_by_toc(self, *args):
        return []

    def retrieval_by_children(self, chunks, tenant_ids):
        return chunks

    def insert_citations(self, answer, *args, **kwargs):
        # A bare answer does not get credit from a fabricated semantic citation.
        return answer, set()
