import io
import json
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.request import OpenerDirector

import pytest
from mem0_oss_mcp.server import _reviewed_call


@pytest.mark.parametrize("failure", [503, 500, 409, "disconnect", "timeout"])
def test_unconfirmed_failures_remain_generic(monkeypatch, failure):
    monkeypatch.setenv("MEM0_REVIEWED_FIXTURE_URL", "http://127.0.0.1:1")
    def fail(*args, **kwargs):
        if failure == "disconnect":
            raise URLError("synthetic")
        if failure == "timeout":
            raise TimeoutError()
        detail = {"code": "other" if failure == 409 else "growth_budget_exceeded", "retryable": False}
        raise HTTPError("http://127.0.0.1:1", failure, "", {}, io.BytesIO(json.dumps({"detail": detail}).encode()))
    monkeypatch.setattr(OpenerDirector, "open", fail)
    result = _reviewed_call(1, "submit_reviewed_memory", {"ref":"a"*64}, "synthetic")["result"]
    assert result["isError"]
    assert result["content"][0]["text"] == "Reviewed operation unavailable"

def test_confirmed_budget_rejection_reaches_mcp(monkeypatch):
    monkeypatch.setenv("MEM0_REVIEWED_FIXTURE_URL", "http://127.0.0.1:1")
    detail = {"code": "growth_budget_exceeded", "retryable": False}
    def fail(*args, **kwargs):
        raise HTTPError("http://127.0.0.1:1", 409, "", {}, io.BytesIO(json.dumps({"detail": detail}).encode()))
    monkeypatch.setattr(OpenerDirector, "open", fail)
    result = _reviewed_call(1, "submit_reviewed_memory", {"ref": "a"*64}, "synthetic")["result"]
    assert result["isError"] and json.loads(result["content"][0]["text"]) == detail


def test_truncated_409_returns_generic_tool_error(monkeypatch):
    class InterruptedBody(io.BytesIO):
        def read(self, size=-1):
            raise IncompleteRead(b'{"detail":')

    monkeypatch.setenv("MEM0_REVIEWED_FIXTURE_URL", "http://127.0.0.1:1")
    def fail(*args, **kwargs):
        raise HTTPError("http://127.0.0.1:1", 409, "", {}, InterruptedBody())
    monkeypatch.setattr(OpenerDirector, "open", fail)
    result = _reviewed_call(1, "submit_reviewed_memory", {"ref": "a"*64}, "synthetic")["result"]
    assert result["isError"] and result["content"][0]["text"] == "Reviewed operation unavailable"
