"""Read-only cumulative MCP tool call statistics."""

import json
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

COUNTS_DIRECTORY = Path(__file__).resolve().parents[3] / "logs"
DEFAULT_PORTS = (9396, 9382)

KNOWN_TOOLS = (
    "ragflow_retrieval",
    "search_documents",
    "get_document_chunks",
    "get_chunk_image",
    "list_knowledge_bases",
    "list_documents",
    "export_document_catalog",
)


class MCPAnalyticsService:
    @staticmethod
    def dashboard() -> dict:
        override = os.environ.get("RAGFLOW_MCP_ANALYTICS_COUNTS_FILE")
        if override:
            paths = [(None, Path(override))]
        else:
            paths = [(port, COUNTS_DIRECTORY / f"mcp-tool-counts-{port}.json") for port in DEFAULT_PORTS]

        counts = Counter(dict.fromkeys(KNOWN_TOOLS, 0))
        sources = []
        modification_times = []
        try:
            for port, path in paths:
                try:
                    # Read contents and timestamp from the same file across atomic replacements.
                    with path.open(encoding="utf-8") as source:
                        saved = json.load(source)
                        modified = os.fstat(source.fileno()).st_mtime
                except FileNotFoundError:
                    # Deployments with only the WorkBuddy instance can still report its counts.
                    if port == 9382:
                        continue
                    raise
                if not isinstance(saved, dict) or any(not isinstance(name, str) or type(count) is not int or count < 0 for name, count in saved.items()):
                    return {"available": False}
                counts.update(saved)
                sources.append({"port": port, "total_count": sum(saved.values())})
                modification_times.append(modified)
        except (OSError, ValueError, UnicodeError):
            return {"available": False}

        total = counts.total()
        retrieval = counts["ragflow_retrieval"] + counts["search_documents"]
        content = counts["get_document_chunks"]
        return {
            "available": True,
            "total_count": total,
            "categories": {
                "retrieval": retrieval,
                "content": content,
                "other": total - retrieval - content,
            },
            "tools": [{"name": name, "count": count} for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))],
            "sources": sources,
            "updated_at": datetime.fromtimestamp(max(modification_times), UTC).isoformat(),
        }
