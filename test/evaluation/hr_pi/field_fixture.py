"""Loopback MCP tools use the same anonymous FAQ index as the baseline."""

from test.evaluation.hr_pi import field_index, fixtures

if __name__ == "__main__":
    fixtures.CORPUS = field_index.CORPUS
    fixtures.rows = field_index.rows
    fixtures.mcp.run(transport="streamable-http")
