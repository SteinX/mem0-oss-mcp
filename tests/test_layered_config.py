from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "mem0-oss" / "scripts"
ADAPTER_DIR = SCRIPTS_DIR / "oss_adapter"
STDIO_BRIDGE = ADAPTER_DIR / "mem0_oss_stdio_bridge.py"
UPSTREAM_DIR = REPO_ROOT / "third_party" / "mem0"

sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(SCRIPTS_DIR))

import mem0_oss_mcp  # noqa: E402
from mem0_oss_mcp import layered_config, server  # noqa: E402
from codex_release import generate_codex_release  # noqa: E402
from release_config import ReleaseError, read_connection  # noqa: E402
from release_host import bind_codex  # noqa: E402


def _clean_env(home: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MEM0_", "_MEM0_OSS_"))
    }
    env["HOME"] = str(home)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return env


def test_version_bumped_to_0_1_11() -> None:
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'(?m)^version\s*=\s*"0\.1\.11"$', pyproject_text) is not None
    assert mem0_oss_mcp.__version__ == "0.1.11"


def test_five_layer_precedence_and_nested_recall_merge(tmp_path: Path) -> None:
    home = tmp_path / "home"
    workspace = home / "workspace" / "ggen"
    nested = workspace / "sub"
    nested.mkdir(parents=True)

    connection_file = tmp_path / "connection.json"
    connection_file.write_text(
        json.dumps(
            {
                "url": "https://bridge.example/mcp",
                "user_id": "conn-top-user",
                "app_id": "conn-top-app",
                "defaults": {
                    "app_id": "defaults-app",
                    "agent_id": "defaults-agent",
                    "auto_flush": True,
                    "min_query_chars": 40,
                    "idle_flush_seconds": 600,
                    "write_filter_regex": ["^DEFAULT_NOISE"],
                    "recall": {"limit": 8, "l1_top_k": 3, "l0_max_chars": 90},
                },
                "workspaces": {
                    "~/workspace/ggen*": {
                        "app_id": "ws-rule-app",
                        "agent_id": "ws-rule-agent",
                        "auto_flush": False,
                        "min_query_chars": 25,
                        "recall": {"l1_top_k": 2},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Layer 1 (built-in) when neither connection nor workspace config exists
    builtin = layered_config.resolve_workspace_config(
        cwd=nested, env=_clean_env(home), home=home
    )
    assert builtin.app_id is None
    assert builtin.agent_id is None
    assert builtin.auto_flush is True
    assert builtin.min_query_chars == 30
    assert builtin.idle_flush_seconds == 900
    assert builtin.write_filter_regex == ()
    assert builtin.recall == layered_config.RecallConfig()

    # Layer 2 (defaults) when cwd does not match any workspace rule
    other_dir = home / "other"
    other_dir.mkdir(parents=True)
    defaults_cfg = layered_config.resolve_workspace_config(
        cwd=other_dir, connection_path=connection_file, env=_clean_env(home), home=home
    )
    assert defaults_cfg.app_id == "defaults-app"
    assert defaults_cfg.agent_id == "defaults-agent"
    assert defaults_cfg.user_id == "conn-top-user"
    assert defaults_cfg.min_query_chars == 40
    assert defaults_cfg.idle_flush_seconds == 600
    assert defaults_cfg.recall == layered_config.RecallConfig(
        limit=8, l1_top_k=3, l0_max_chars=90
    )

    # Layer 3 (workspaces) overrides defaults and deep-merges recall
    ws_cfg = layered_config.resolve_workspace_config(
        cwd=nested, connection_path=connection_file, env=_clean_env(home), home=home
    )
    assert ws_cfg.app_id == "ws-rule-app"
    assert ws_cfg.agent_id == "ws-rule-agent"
    assert ws_cfg.auto_flush is False
    assert ws_cfg.min_query_chars == 25
    assert ws_cfg.idle_flush_seconds == 600
    assert ws_cfg.recall == layered_config.RecallConfig(
        limit=8, l1_top_k=2, l0_max_chars=90
    )

    # Layer 4 (nearest .mem0.config.json) overrides workspaces & deep-merges recall
    (workspace / ".mem0.config.json").write_text(
        json.dumps(
            {
                "agent_id": "local-config-agent",
                "idle_flush_seconds": 120,
                "write_filter_regex": "^LOCAL_LOG:",
                "recall": {"limit": 5, "l0_max_chars": 60},
            }
        ),
        encoding="utf-8",
    )
    local_cfg = layered_config.resolve_workspace_config(
        cwd=nested, connection_path=connection_file, env=_clean_env(home), home=home
    )
    assert local_cfg.app_id == "ws-rule-app"  # inherited from Layer 3
    assert local_cfg.agent_id == "local-config-agent"  # overridden by Layer 4
    assert local_cfg.auto_flush is False  # inherited from Layer 3
    assert local_cfg.min_query_chars == 25  # inherited from Layer 3
    assert local_cfg.idle_flush_seconds == 120  # overridden by Layer 4
    assert local_cfg.write_filter_regex == ("^LOCAL_LOG:",)
    assert local_cfg.recall == layered_config.RecallConfig(
        limit=5, l1_top_k=2, l0_max_chars=60
    )

    # Empty env vars must NOT shadow lower layers; non-empty env vars MUST win (Layer 5)
    env_with_empty = {
        **_clean_env(home),
        "MEM0_CODE_MIN_QUERY_CHARS": "   ",
        "MEM0_AGENT_ID": "",
        "MEM0_RECALL_LIMIT": "",
    }
    no_shadow = layered_config.resolve_workspace_config(
        cwd=nested, connection_path=connection_file, env=env_with_empty, home=home
    )
    assert no_shadow == local_cfg

    explicit_env = {
        **_clean_env(home),
        "MEM0_APP_ID": "env-app",
        "MEM0_AGENT_ID": "env-agent",
        "MEM0_CODE_AUTO_FLUSH": "true",
        "MEM0_CODE_MIN_QUERY_CHARS": "12",
        "MEM0_CODE_IDLE_FLUSH_SECONDS": "0",
        "MEM0_WRITE_FILTER_REGEX": '["^ENV_A:", "^ENV_B:"]',
        "MEM0_RECALL_LIMIT": "4",
        "MEM0_RECALL_L1_TOP_K": "1",
        "MEM0_RECALL_L0_MAX_CHARS": "45",
    }
    env_cfg = layered_config.resolve_workspace_config(
        cwd=nested, connection_path=connection_file, env=explicit_env, home=home
    )
    assert env_cfg.app_id == "env-app"
    assert env_cfg.agent_id == "env-agent"
    assert env_cfg.auto_flush is True
    assert env_cfg.min_query_chars == 12
    assert env_cfg.idle_flush_seconds == 0
    assert env_cfg.write_filter_regex == ("^ENV_A:", "^ENV_B:")
    assert env_cfg.recall == layered_config.RecallConfig(
        limit=4, l1_top_k=1, l0_max_chars=45
    )

    # Bracket character-class regex in env is preserved as a single regex (not misparsed as JSON)
    charclass_env = {**_clean_env(home), "MEM0_WRITE_FILTER_REGEX": r"[0-9]+ AP"}
    charclass_cfg = layered_config.resolve_workspace_config(
        cwd=nested, connection_path=connection_file, env=charclass_env, home=home
    )
    assert charclass_cfg.write_filter_regex == (r"[0-9]+ AP",)

    # Empty recall {} inherits from lower layers (workspaces/defaults); explicit recall: null clears it
    sub_empty_recall = nested / "empty-recall"
    sub_empty_recall.mkdir()
    (sub_empty_recall / ".mem0.config.json").write_text(
        json.dumps({"recall": {}}), encoding="utf-8"
    )
    empty_recall_cfg = layered_config.resolve_workspace_config(
        cwd=sub_empty_recall,
        connection_path=connection_file,
        env=_clean_env(home),
        home=home,
    )
    assert empty_recall_cfg.recall == layered_config.RecallConfig(
        limit=8, l1_top_k=2, l0_max_chars=90
    )

    sub_null_recall = nested / "null-recall"
    sub_null_recall.mkdir()
    (sub_null_recall / ".mem0.config.json").write_text(
        json.dumps({"recall": None}), encoding="utf-8"
    )
    null_recall_cfg = layered_config.resolve_workspace_config(
        cwd=sub_null_recall,
        connection_path=connection_file,
        env=_clean_env(home),
        home=home,
    )
    assert null_recall_cfg.recall == layered_config.RecallConfig()


def test_upward_lookup_stops_at_home_inclusive_and_never_above(tmp_path: Path) -> None:
    above_home = tmp_path / "root-parent"
    home = above_home / "user-home"
    sub = home / "projects" / "app" / "nested"
    outside = above_home / "outside"
    sub.mkdir(parents=True)
    outside.mkdir(parents=True)

    # Config ABOVE $HOME must never be read
    (above_home / ".mem0.config.json").write_text(
        json.dumps({"app_id": "forbidden-above-home"}), encoding="utf-8"
    )
    assert (
        layered_config.find_nearest_workspace_config(sub, home=home, env=_clean_env(home))
        is None
    )
    assert (
        layered_config.find_nearest_workspace_config(outside, home=home, env=_clean_env(home))
        is None
    )

    # Config AT $HOME IS included (both from nested dir and from $HOME itself)
    (home / ".mem0.config.json").write_text(
        json.dumps({"app_id": "home-app"}), encoding="utf-8"
    )
    assert (
        layered_config.find_nearest_workspace_config(sub, home=home, env=_clean_env(home))
        == (home / ".mem0.config.json").resolve()
    )
    assert (
        layered_config.find_nearest_workspace_config(home, home=home, env=_clean_env(home))
        == (home / ".mem0.config.json").resolve()
    )

    # Nearest config shadows ancestor config
    (home / "projects" / ".mem0.config.json").write_text(
        json.dumps({"app_id": "projects-app"}), encoding="utf-8"
    )
    assert (
        layered_config.find_nearest_workspace_config(sub, home=home, env=_clean_env(home))
        == (home / "projects" / ".mem0.config.json").resolve()
    )


def test_workspaces_matching_specificity_and_formats(tmp_path: Path) -> None:
    home = tmp_path / "home"
    bots = home / ".orca" / "bots"
    ggen5 = bots / "ggen-5"
    ggen5_sub = ggen5 / "work"
    ggen_other = bots / "ggen-alpha"
    ggen2_dir = home / "Workspace" / "GGen2"
    ggen_dir = home / "Workspace" / "GGen"
    for path in (ggen5_sub, ggen_other, ggen2_dir, ggen_dir):
        path.mkdir(parents=True)

    workspaces_dict = {
        "~/.orca/bots": {"agent_id": "generic-bots"},
        "~/.orca/bots/ggen*": {"agent_id": "ggen-glob"},
        "~/.orca/bots/ggen-5": {"agent_id": "ggen5-exact"},
        f"{home}/Workspace/GGen": {"agent_id": "ggen-workspace"},
    }

    matched, cfg = layered_config.match_workspace_rule(workspaces_dict, ggen5, home)
    assert matched == "~/.orca/bots/ggen-5"
    assert cfg["agent_id"] == "ggen5-exact"

    matched_sub, cfg_sub = layered_config.match_workspace_rule(
        workspaces_dict, ggen5_sub, home
    )
    assert matched_sub == "~/.orca/bots/ggen-5"
    assert cfg_sub["agent_id"] == "ggen5-exact"

    matched_glob, cfg_glob = layered_config.match_workspace_rule(
        workspaces_dict, ggen_other, home
    )
    assert matched_glob == "~/.orca/bots/ggen*"
    assert cfg_glob["agent_id"] == "ggen-glob"

    # Segment boundary: Workspace/GGen must NOT match Workspace/GGen2
    matched_ggen2, _ = layered_config.match_workspace_rule(
        workspaces_dict, ggen2_dir, home
    )
    assert matched_ggen2 is None

    # List-of-rules format also supported
    workspaces_list = [
        {"path": "~/.orca/bots/*", "agent_id": "wildcard"},
        {"pattern": "~/.orca/bots/ggen-*", "config": {"agent_id": "ggen-dash"}},
    ]
    matched_list, cfg_list = layered_config.match_workspace_rule(
        workspaces_list, ggen_other, home
    )
    assert matched_list == "~/.orca/bots/ggen-*"
    assert cfg_list["agent_id"] == "ggen-dash"


def test_read_connection_accepts_layered_fields_and_rejects_unknown_keys(
    tmp_path: Path,
) -> None:
    valid = tmp_path / "connection.json"
    valid.write_text(
        json.dumps(
            {
                "url": "https://bridge.example/mcp",
                "agent_id": "default-agent",
                "defaults": {"auto_flush": True},
                "workspaces": {"~/.orca/bots/ggen*": {"auto_flush": False}},
            }
        ),
        encoding="utf-8",
    )
    parsed = read_connection(valid)
    assert parsed["agent_id"] == "default-agent"
    assert parsed["defaults"] == {"auto_flush": True}
    assert "~/.orca/bots/ggen*" in parsed["workspaces"]

    invalid = tmp_path / "bad-connection.json"
    invalid.write_text(
        json.dumps({"url": "https://bridge.example/mcp", "token": "secret"}),
        encoding="utf-8",
    )
    with pytest.raises(ReleaseError):
        read_connection(invalid)


def test_malformed_unreadable_and_invalid_regex_fail_open(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    work = home / "proj"
    work.mkdir(parents=True)
    conn = tmp_path / "connection.json"
    conn.write_text(
        json.dumps(
            {
                "url": "https://bridge.example/mcp",
                "defaults": {"app_id": "fallback-app", "min_query_chars": 42},
            }
        ),
        encoding="utf-8",
    )

    # Malformed JSON falls back to connection.json without crashing
    cfg_file = work / ".mem0.config.json"
    cfg_file.write_text("{not-valid-json", encoding="utf-8")
    resolved = layered_config.resolve_workspace_config(
        cwd=work, connection_path=conn, env=_clean_env(home), home=home
    )
    assert resolved.app_id == "fallback-app"
    assert resolved.min_query_chars == 42
    assert "warning:" in capsys.readouterr().err

    # Unreadable file falls back cleanly
    cfg_file.write_text(json.dumps({"app_id": "unreachable"}), encoding="utf-8")
    orig_read_text = Path.read_text

    def fail_read(self: Path, *args, **kwargs):
        if self.name == ".mem0.config.json":
            raise PermissionError("permission denied")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_read)
    resolved_unreadable = layered_config.resolve_workspace_config(
        cwd=work, connection_path=conn, env=_clean_env(home), home=home
    )
    assert resolved_unreadable.app_id == "fallback-app"
    assert "warning:" in capsys.readouterr().err
    monkeypatch.undo()

    # Invalid regex entry warns and fails open while preserving valid sibling regex
    kept, dropped = layered_config.filter_write_messages(
        [
            {"role": "user", "content": "AP: 12/20 stamina tick"},
            {"role": "user", "content": "Decided to isolate GGen memory bucket"},
        ],
        ["[unclosed", r"^AP:\s*\d+"],
    )
    assert dropped == 1
    assert [m["content"] for m in kept] == ["Decided to isolate GGen memory bucket"]
    assert "invalid write_filter_regex" in capsys.readouterr().err


def test_server_layered_config_isolation_write_filter_and_recall_shaping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    work = home / "GGen"
    work.mkdir(parents=True)
    (work / ".mem0.config.json").write_text(
        json.dumps(
            {
                "app_id": "ggen-app",
                "agent_id": "ggen-agent",
                "write_filter_regex": [r"^AP:\s*\d+", r"\[six-lock\]"],
                "recall": {"limit": 3, "l1_top_k": 1, "l0_max_chars": 20},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MEM0_APP_ID", raising=False)
    monkeypatch.delenv("MEM0_PROJECT_ID", raising=False)
    monkeypatch.delenv("MEM0_AGENT_ID", raising=False)
    monkeypatch.delenv("MEM0_OSS_CLIENT_CONFIG", raising=False)
    monkeypatch.chdir(work)

    calls: list[tuple[str, str, dict]] = []

    def fake_backend(method: str, path: str, body=None, query=None):
        calls.append((method, path, body or query or {}))
        if path == "/search":
            return {
                "results": [
                    {"id": "m1", "memory": "Full first memory text exceeding twenty chars"},
                    {"id": "m2", "memory": "Second memory text exceeding twenty chars"},
                    {"id": "m3", "memory": "Third memory text exceeding twenty chars"},
                    {"id": "m4", "memory": "Fourth memory should be trimmed by limit"},
                ],
                "count": 4,
            }
        if path == "/memories" and method == "GET":
            return {
                "results": [
                    {
                        "id": "g1",
                        "user_id": "codex",
                        "agent_id": "ggen-agent",
                        "metadata": {"app_id": "ggen-app"},
                    },
                    {
                        "id": "other",
                        "user_id": "codex",
                        "agent_id": "other-agent",
                        "metadata": {"app_id": "other-app"},
                    },
                ]
            }
        return {"id": "created-1", "results": [{"id": "created-1"}]}

    with (
        patch.object(server.Config, "sidecar_base_url", ""),
        patch.object(server, "_backend", side_effect=fake_backend),
    ):
        # Noise-only add_memory is skipped cleanly with 0 backend calls
        skipped = server.add_memory({"text": "AP: 120 [six-lock] heartbeat"})
        assert skipped["status"] == "SKIPPED"
        assert skipped["skipped"] is True
        assert skipped["filtered_count"] == 1
        assert calls == []

        # Partial messages list filters noise turns and passes remaining with app_id/agent_id
        partial = server.add_memory(
            {
                "messages": [
                    {"role": "user", "content": "AP: 80 stamina"},
                    {"role": "assistant", "content": "Use GGen dedicated bucket"},
                ]
            }
        )
        assert partial["status"] == "SUCCEEDED"
        assert len(calls) == 1
        assert calls[0][2]["agent_id"] == "ggen-agent"
        assert calls[0][2]["metadata"]["app_id"] == "ggen-app"
        assert calls[0][2]["messages"] == [
            {"role": "assistant", "content": "Use GGen dedicated bucket"}
        ]

        # search_memories applies app_id, agent_id, recall.limit=3, L1 top-1, L0 <=20 chars
        searched = server.search_memories({"query": "bucket policy"})
        search_call = calls[1]
        assert search_call[2]["filters"] == {
            "app_id": "ggen-app",
            "agent_id": "ggen-agent",
        }
        assert len(searched["results"]) == 3
        assert searched["count"] == 3
        assert (
            searched["results"][0]["memory"]
            == "Full first memory text exceeding twenty chars"
        )
        assert len(searched["results"][1]["memory"]) <= 20
        assert searched["results"][1]["memory"].endswith("…")
        assert len(searched["results"][2]["memory"]) <= 20
        assert searched["results"][2]["memory"].endswith("…")

        # Explicit caller top_k overrides recall.limit while still applying L1/L0
        searched_override = server.search_memories({"query": "bucket", "top_k": 2})
        assert len(searched_override["results"]) == 2
        assert (
            searched_override["results"][0]["memory"]
            == "Full first memory text exceeding twenty chars"
        )
        assert searched_override["results"][1]["memory"].endswith("…")

        # get_memories filters by layered app_id and agent_id
        listed = server.get_memories({"user_id": "codex"})
        assert [row["id"] for row in listed["results"]] == ["g1"]

        # delete_all_memories STILL requires explicit scope
        with pytest.raises(ValueError, match="requires user_id, agent_id, run_id, or app_id"):
            server.delete_all_memories({})


def test_stdio_bridge_applies_layered_config_and_hot_reloads(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work = home / "GGen"
    work.mkdir(parents=True)
    (work / ".mem0.config.json").write_text(
        json.dumps(
            {
                "app_id": "ggen-app",
                "agent_id": "ggen-bot",
                "write_filter_regex": r"^NOISE:",
                "recall": {"limit": 2, "l1_top_k": 1, "l0_max_chars": 15},
            }
        ),
        encoding="utf-8",
    )

    received: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            msg = json.loads(self.rfile.read(length))
            received.append(msg)
            name = msg.get("params", {}).get("name")
            if name == "search_memories":
                payload = {
                    "results": [
                        {"id": "1", "memory": "First L1 memory stays full length"},
                        {"id": "2", "memory": "Second L0 memory must be truncated"},
                        {"id": "3", "memory": "Third exceeds recall limit"},
                    ],
                    "count": 3,
                }
            else:
                payload = {"event_id": "evt-1", "status": "SUCCEEDED"}
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    server_http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server_http.serve_forever, daemon=True)
    thread.start()
    try:
        env = _clean_env(home)
        env["MEM0_OSS_MCP_URL"] = f"http://127.0.0.1:{server_http.server_port}/mcp"
        env["MEM0_OSS_MCP_TOKEN"] = "fixture-token"

        proc = subprocess.Popen(
            [sys.executable, str(STDIO_BRIDGE)],
            cwd=work,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin is not None and proc.stdout is not None

        # 1. Filtered add_memory is skipped locally with 0 HTTP calls
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "add_memory", "arguments": {"text": "NOISE: ping"}},
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        resp1 = json.loads(proc.stdout.readline())
        payload1 = json.loads(resp1["result"]["content"][0]["text"])
        assert payload1["status"] == "SKIPPED"
        assert received == []

        # 2. search_memories gets app_id/agent_id/top_k injected and shapes L1/L0
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "search_memories", "arguments": {"query": "rules"}},
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        resp2 = json.loads(proc.stdout.readline())
        payload2 = json.loads(resp2["result"]["content"][0]["text"])
        assert received[0]["params"]["arguments"] == {
            "query": "rules",
            "app_id": "ggen-app",
            "agent_id": "ggen-bot",
            "top_k": 2,
        }
        assert len(payload2["results"]) == 2
        assert payload2["results"][0]["memory"] == "First L1 memory stays full length"
        assert len(payload2["results"][1]["memory"]) <= 15
        assert payload2["results"][1]["memory"].endswith("…")

        # 3. Hot-reload: edit .mem0.config.json while stdio bridge stays running
        (work / ".mem0.config.json").write_text(
            json.dumps({"app_id": "ggen-v2", "agent_id": "ggen-bot-v2"}),
            encoding="utf-8",
        )
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "add_memory", "arguments": {"text": "Important fact"}},
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        resp3 = json.loads(proc.stdout.readline())
        assert json.loads(resp3["result"]["content"][0]["text"])["status"] == "SUCCEEDED"
        assert received[1]["params"]["arguments"]["app_id"] == "ggen-v2"
        assert received[1]["params"]["arguments"]["agent_id"] == "ggen-bot-v2"

        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
    finally:
        server_http.shutdown()
        thread.join(timeout=5)


def test_native_codex_hooks_layered_config_recall_auto_flush_and_write_filter(
    tmp_path: Path,
) -> None:
    if not (UPSTREAM_DIR / "integrations/codex-plugin/core/memory_core.py").is_file():
        pytest.skip("initialize third_party/mem0 to verify native Codex hook runtime")

    home = tmp_path / "home"
    ggen_bot = home / ".orca" / "bots" / "ggen-5"
    ggen_repo = home / "Documents" / "Sync" / "Workspace" / "GGen"
    ggen_bot.mkdir(parents=True)
    ggen_repo.mkdir(parents=True)

    built = tmp_path / "codex-release"
    generate_codex_release(UPSTREAM_DIR, built, "0.1.11+oss.test")

    requests: list[tuple[str, dict]] = []

    class McpHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            params = msg.get("params", {})
            name = params.get("name")
            args = params.get("arguments", {})
            requests.append((name, args))
            if name == "search_memories":
                payload = {
                    "results": [
                        {
                            "id": "mem-1",
                            "memory": "First L1 rule stays completely intact for the model",
                            "created_at": "2026-12-16T00:00:00Z",
                            "updated_at": "2026-12-16T00:00:00Z",
                        },
                        {
                            "id": "mem-2",
                            "memory": "Second L0 rule should be cleanly truncated at twenty chars",
                            "created_at": "2026-12-16T00:00:00Z",
                            "updated_at": "2026-12-16T00:00:00Z",
                        },
                        {
                            "id": "mem-3",
                            "memory": "Third L0 rule also truncated cleanly",
                            "created_at": "2026-12-16T00:00:00Z",
                            "updated_at": "2026-12-16T00:00:00Z",
                        },
                    ]
                }
            elif name == "add_memory":
                payload = {"event_id": "evt-add-1", "status": "SUCCEEDED"}
            elif name == "get_event_status":
                payload = {"event_id": "evt-add-1", "status": "SUCCEEDED", "result_count": 1}
            else:
                payload = {}
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    server_http = ThreadingHTTPServer(("127.0.0.1", 0), McpHandler)
    thread = threading.Thread(target=server_http.serve_forever, daemon=True)
    thread.start()

    try:
        conn_file = tmp_path / "codex" / "connection.json"
        conn_file.parent.mkdir(parents=True)
        conn_file.write_text(
            json.dumps(
                {
                    "url": f"http://127.0.0.1:{server_http.server_port}/mcp",
                    "user_id": "steinx",
                    "workspaces": {
                        "~/.orca/bots/ggen*": {
                            "app_id": "ggen",
                            "agent_id": "ggen-bot",
                            "auto_flush": False,
                            "min_query_chars": 10,
                            "recall": {"limit": 2, "l1_top_k": 1, "l0_max_chars": 20},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        bind_codex(built, conn_file, built)
        hooks_json = json.loads((built / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]

        def run_hook(event: str, payload: dict, *, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            cmd = hooks_json[event][0]["hooks"][0]["command"]
            env = {
                **_clean_env(home),
                "PLUGIN_ROOT": str(built),
                "MEM0_OSS_MCP_TOKEN": "fixture-token",
                **(extra_env or {}),
            }
            return subprocess.run(
                ["/bin/sh", "-c", cmd],
                cwd=tmp_path,
                input=json.dumps(payload),
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
                check=True,
            )

        # 1. UserPromptSubmit resolves ~/.orca/bots/ggen-5 from hook payload cwd,
        # honors min_query_chars=10, recall.limit=2, L1 top-1, L0 max 20 chars!
        prompt_out = run_hook(
            "UserPromptSubmit",
            {
                "session_id": "sess-ggen-bot",
                "cwd": str(ggen_bot),
                "prompt": "Check GGen rules",  # 16 chars: <30 builtin, >=10 workspace
            },
        )
        assert prompt_out.stdout.strip()
        injected = json.loads(prompt_out.stdout)["hookSpecificOutput"]["additionalContext"]
        assert "First L1 rule stays completely intact for the model" in injected
        assert "Second L0 rule shou…" in injected
        assert "mem-3" not in injected
        search_reqs = [args for name, args in requests if name == "search_memories"]
        assert len(search_reqs) == 1
        assert search_reqs[0]["top_k"] == 2
        assert search_reqs[0]["filters"] == {
            "AND": [{"user_id": "steinx"}, {"app_id": "ggen"}, {"agent_id": "ggen-bot"}]
        }

        # 2. auto_flush=False disables stop/pre-compact/session-end flushes cleanly
        run_hook(
            "Stop",
            {
                "session_id": "sess-ggen-bot",
                "cwd": str(ggen_bot),
                "last_assistant_message": "Stamina ticked.",
            },
        )
        pre_compact_out = run_hook(
            "PreCompact",
            {"session_id": "sess-ggen-bot", "cwd": str(ggen_bot)},
            extra_env={"MEM0_CODE_SYNC_FLUSH": "1"},
        )
        session_end_out = run_hook(
            "SessionEnd",
            {"session_id": "sess-ggen-bot", "cwd": str(ggen_bot)},
            extra_env={"MEM0_CODE_SYNC_FLUSH": "1"},
        )
        assert pre_compact_out.stdout == ""
        assert session_end_out.stdout == ""
        assert not list((tmp_path / "codex/data/pending").glob("*.json")) if (tmp_path / "codex/data/pending").exists() else True
        assert [args for name, args in requests if name == "add_memory"] == []

        # Also verify flush_worker.py skips and cleans up handoff when auto_flush is false
        pending_dir = tmp_path / "codex/data/pending"
        pending_dir.mkdir(parents=True, exist_ok=True)
        running_handoff = pending_dir / "manual-test.running"
        running_handoff.write_text(
            json.dumps(
                {
                    "hook_input": {"session_id": "sess-ggen-bot", "cwd": str(ggen_bot)},
                    "reason": "idle",
                }
            ),
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, str(built / "core/flush_worker.py"), str(running_handoff)],
            cwd=tmp_path,
            env={
                **_clean_env(home),
                "MEM0_OSS_CLIENT_CONFIG": str(conn_file),
                "MEM0_CODE_DATA_DIR": str(tmp_path / "codex/data"),
                "MEM0_OSS_MCP_TOKEN": "fixture-token",
            },
            text=True,
            capture_output=True,
            timeout=10,
            check=True,
        )
        assert not running_handoff.exists()
        assert [args for name, args in requests if name == "add_memory"] == []

        # 3. Repo .mem0.config.json enables write_filter_regex: full noise skip -> 0 writes,
        # partial noise -> only non-noise turns sent with configured app_id & agent_id
        (ggen_repo / ".mem0.config.json").write_text(
            json.dumps(
                {
                    "app_id": "ggen",
                    "agent_id": "ggen-main",
                    "auto_flush": True,
                    "write_filter_regex": [r"^NOISE:", r"^HEARTBEAT$"],
                }
            ),
            encoding="utf-8",
        )
        run_hook(
            "UserPromptSubmit",
            {"session_id": "sess-noise-only", "cwd": str(ggen_repo), "prompt": "NOISE: tick"},
        )
        run_hook(
            "Stop",
            {
                "session_id": "sess-noise-only",
                "cwd": str(ggen_repo),
                "last_assistant_message": "HEARTBEAT",
            },
        )
        noise_flush = run_hook(
            "SessionEnd",
            {"session_id": "sess-noise-only", "cwd": str(ggen_repo)},
            extra_env={"MEM0_CODE_SYNC_FLUSH": "1"},
        )
        assert json.loads(noise_flush.stdout)["status"] == "nothing-to-flush"
        assert [args for name, args in requests if name == "add_memory"] == []

        run_hook(
            "UserPromptSubmit",
            {"session_id": "sess-mixed", "cwd": str(ggen_repo), "prompt": "NOISE: skip me"},
        )
        run_hook(
            "Stop",
            {
                "session_id": "sess-mixed",
                "cwd": str(ggen_repo),
                "last_assistant_message": "Persist this real architectural decision.",
            },
        )
        mixed_flush = run_hook(
            "SessionEnd",
            {"session_id": "sess-mixed", "cwd": str(ggen_repo)},
            extra_env={"MEM0_CODE_SYNC_FLUSH": "1"},
        )
        assert json.loads(mixed_flush.stdout)["status"] == "semantic-succeeded"
        add_reqs = [args for name, args in requests if name == "add_memory"]
        assert len(add_reqs) == 1
        assert add_reqs[0]["app_id"] == "ggen"
        assert add_reqs[0]["agent_id"] == "ggen-main"
        assert add_reqs[0]["user_id"] == "steinx"
        assert add_reqs[0]["messages"] == [
            {"role": "assistant", "content": "Persist this real architectural decision."}
        ]
    finally:
        server_http.shutdown()
        thread.join(timeout=5)


def test_automatic_workspace_inference_preserved_when_ids_omitted(
    tmp_path: Path,
) -> None:
    if not (UPSTREAM_DIR / "integrations/codex-plugin/core/memory_core.py").is_file():
        pytest.skip("initialize third_party/mem0 to verify native Codex fallback inference")

    home = tmp_path / "home"
    git_repo = home / "work" / "checkout-dir"
    plain_dir = home / "work" / "plain-project"
    git_repo.mkdir(parents=True)
    plain_dir.mkdir(parents=True)

    subprocess.run(["git", "-C", str(git_repo), "init", "-q"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(git_repo),
            "remote",
            "add",
            "origin",
            "https://github.com/example-org/auto-inferred-repo.git",
        ],
        check=True,
    )
    # Non-identity settings in .mem0.config.json must still preserve automatic app_id/agent_id inference
    (git_repo / ".mem0.config.json").write_text(
        json.dumps({"min_query_chars": 10}), encoding="utf-8"
    )
    (plain_dir / ".mem0.config.json").write_text(
        json.dumps({"min_query_chars": 10}), encoding="utf-8"
    )

    built = tmp_path / "codex-release"
    generate_codex_release(UPSTREAM_DIR, built, "0.1.11+oss.fallback")

    requests: list[tuple[str, dict]] = []

    class McpHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            params = msg.get("params", {})
            name = params.get("name")
            args = params.get("arguments", {})
            requests.append((name, args))
            if name == "search_memories":
                payload = {"results": []}
            elif name == "add_memory":
                payload = {"event_id": "evt-fallback", "status": "SUCCEEDED"}
            elif name == "get_event_status":
                payload = {"event_id": "evt-fallback", "status": "SUCCEEDED", "result_count": 1}
            else:
                payload = {}
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    server_http = ThreadingHTTPServer(("127.0.0.1", 0), McpHandler)
    thread = threading.Thread(target=server_http.serve_forever, daemon=True)
    thread.start()

    try:
        conn_file = tmp_path / "codex" / "connection.json"
        conn_file.parent.mkdir(parents=True)
        conn_file.write_text(
            json.dumps(
                {
                    "url": f"http://127.0.0.1:{server_http.server_port}/mcp",
                    "user_id": "steinx",
                }
            ),
            encoding="utf-8",
        )
        bind_codex(built, conn_file, built)
        hooks_json = json.loads((built / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]

        def run_hook(event: str, payload: dict, *, extra_env: dict[str, str] | None = None) -> None:
            cmd = hooks_json[event][0]["hooks"][0]["command"]
            env = {
                **_clean_env(home),
                "PLUGIN_ROOT": str(built),
                "MEM0_OSS_MCP_TOKEN": "fixture-token",
                **(extra_env or {}),
            }
            subprocess.run(
                ["/bin/sh", "-c", cmd],
                cwd=tmp_path,
                input=json.dumps(payload),
                env=env,
                text=True,
                capture_output=True,
                timeout=10,
                check=True,
            )

        # 1. Git repo falls back to owner-repo app_id & repo.project_id agent_id
        run_hook(
            "UserPromptSubmit",
            {"session_id": "sess-git", "cwd": str(git_repo), "prompt": "Check auto inference"},
        )
        run_hook(
            "Stop",
            {"session_id": "sess-git", "cwd": str(git_repo), "last_assistant_message": "Fact from git repo."},
        )
        run_hook(
            "SessionEnd",
            {"session_id": "sess-git", "cwd": str(git_repo)},
            extra_env={"MEM0_CODE_SYNC_FLUSH": "1"},
        )

        # 2. Non-git directory falls back to directory basename app_id & local-<app>-<hash> agent_id
        run_hook(
            "UserPromptSubmit",
            {"session_id": "sess-plain", "cwd": str(plain_dir), "prompt": "Check plain inference"},
        )
        run_hook(
            "Stop",
            {"session_id": "sess-plain", "cwd": str(plain_dir), "last_assistant_message": "Fact from plain dir."},
        )
        run_hook(
            "SessionEnd",
            {"session_id": "sess-plain", "cwd": str(plain_dir)},
            extra_env={"MEM0_CODE_SYNC_FLUSH": "1"},
        )

        search_reqs = [args for name, args in requests if name == "search_memories"]
        add_reqs = [args for name, args in requests if name == "add_memory"]
        assert len(search_reqs) == 2
        assert search_reqs[0]["filters"] == {
            "AND": [{"user_id": "steinx"}, {"app_id": "example-org-auto-inferred-repo"}]
        }
        assert search_reqs[1]["filters"] == {
            "AND": [{"user_id": "steinx"}, {"app_id": "plain-project"}]
        }
        assert len(add_reqs) == 2
        assert add_reqs[0]["app_id"] == "example-org-auto-inferred-repo"
        assert add_reqs[0]["agent_id"].startswith("example-org-auto-inferred-repo-")
        assert add_reqs[1]["app_id"] == "plain-project"
        assert add_reqs[1]["agent_id"].startswith("local-plain-project-")

        # 3. Stdio bridge does not inject app_id or agent_id when omitted from config
        bridge_env = {
            **_clean_env(home),
            "MEM0_OSS_CLIENT_CONFIG": str(conn_file),
            "MEM0_OSS_MCP_URL": f"http://127.0.0.1:{server_http.server_port}/mcp",
            "MEM0_OSS_MCP_TOKEN": "fixture-token",
        }
        bridge_res = subprocess.run(
            [sys.executable, str(STDIO_BRIDGE)],
            cwd=git_repo,
            env=bridge_env,
            input=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "search_memories", "arguments": {"query": "auto"}},
                }
            )
            + "\n",
            text=True,
            capture_output=True,
            timeout=10,
            check=True,
        )
        assert json.loads(bridge_res.stdout)["result"]["content"][0]["text"]
        bridge_search = [args for name, args in requests if name == "search_memories"][-1]
        assert bridge_search == {"query": "auto"}
    finally:
        server_http.shutdown()
        thread.join(timeout=5)

