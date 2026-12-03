"""The ordinary MCP endpoint must never advertise the reviewed tools."""
from mem0_oss_mcp import server


def test_reviewed_discovery_is_separate(monkeypatch):
    monkeypatch.delenv("MEM0_REVIEWED_FIXTURE_URL", raising=False)
    assert server._review_base() is None
    baseline = server.tool_schema()
    monkeypatch.setenv("MEM0_REVIEWED_FIXTURE_URL", "http://127.0.0.1:9001")
    assert server._review_base()
    assert server.tool_schema() == baseline
    assert set(server._REVIEW_TOOLS).isdisjoint(tool["name"] for tool in baseline)


def test_reviewed_destination_and_arguments_fail_closed(monkeypatch):
    monkeypatch.setenv("MEM0_REVIEWED_FIXTURE_URL", "https://example.invalid")
    assert server._review_base() is None
    monkeypatch.setenv("MEM0_REVIEWED_FIXTURE_URL", "http://127.0.0.1:9001")
    result = server._reviewed_call(1, "submit_reviewed_memory", {"body": "unapproved"}, "fixture")
    assert result["result"]["isError"] is True
