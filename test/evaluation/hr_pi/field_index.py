"""Local BM25 character-bigram index over vetted, de-identified FAQ evidence."""

import json
import math
import re
from collections import Counter
from pathlib import Path

from test.evaluation.hr_pi.snapshot import Retriever as BaseRetriever
from test.evaluation.hr_pi.snapshot import python_chunk

HERE = Path(__file__).resolve().parent
CASES = json.loads((HERE / "field_cases.json").read_text())
# Each entry is an isolated evidence snippet, with a synthetic title and document ID.
CORPUS = [(case["chunk"], case["title"] + ".txt", (), f"{case['title']}。{case['evidence']}") for case in CASES]


def terms(text):
    words = re.findall(r"[a-z]+|[\u3400-\u9fff]+|\d+", text.casefold())
    return Counter(term for word in words for term in ([word] if len(word) == 1 or word.isascii() else [word[i : i + 2] for i in range(len(word) - 1)]))


INDEX = {row[0]: terms(row[1] + " " + row[3]) for row in CORPUS}
FREQUENCY = Counter(term for counts in INDEX.values() for term in counts)
MEAN_LENGTH = sum(sum(counts.values()) for counts in INDEX.values()) / len(INDEX)


def rows(query, doc_ids=None):
    query_terms = terms(query)
    scores = []
    for row in CORPUS:
        if doc_ids and "doc-" + row[0] not in doc_ids:
            continue
        counts = INDEX[row[0]]
        length_factor = 1.2 * (0.25 + 0.75 * sum(counts.values()) / MEAN_LENGTH)
        score = sum(math.log1p((len(INDEX) - FREQUENCY[t] + 0.5) / (FREQUENCY[t] + 0.5)) * 2.2 * counts[t] / (counts[t] + length_factor) for t in query_terms.keys() & counts.keys())
        if score:
            scores.append((score, row))
    scores.sort(key=lambda item: (-item[0], item[1][0]))
    return [r for s, r in scores[:5] if s >= 0.3 * scores[0][0]]


class Retriever(BaseRetriever):
    async def retrieval(self, question, *args, doc_ids=None, **kwargs):
        self.queries.append(question)
        chunks = [python_chunk(r) for r in rows(question, doc_ids)]
        return {"chunks": chunks, "doc_aggs": [{"doc_id": c["doc_id"], "doc_name": c["docnm_kwd"], "count": 1} for c in chunks], "total": len(chunks)}
