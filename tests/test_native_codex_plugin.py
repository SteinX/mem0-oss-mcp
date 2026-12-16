from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_codex_plugin_installer import INSTALLER, write_json


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_native_codex_hooks_run_with_private_oss_configuration(tmp_path: Path, transport: str) -> None:
    upstream = tmp_path / "upstream" / "integrations" / "codex-plugin"
    write_json(upstream / ".codex-plugin" / "plugin.json", {
        "name": "mem0", "version": "0.3.3", "skills": "./skills/",
        "hooks": "./hooks/hooks.json", "mcpServers": "./.mcp.json",
    })
    write_json(upstream / "hooks" / "hooks.json", {"hooks": {"SessionStart": [{
        "hooks": [{"type": "command", "command":
            'python3 "${PLUGIN_ROOT}/core/probe.py" --data "${PLUGIN_DATA}"'}],
    }]}})
    core = upstream / "core"
    core.mkdir()
    (core / "memory_core.py").write_text(
        'from __future__ import annotations\n'
        'def send(packet_id, index, body, messages):\n'
        '    return capture(\n                {**body, "messages": messages},\n                15,\n    )\n'
        'def _result_count(response: dict[str, Any] | list[Any]) -> int:\n'
        '    if isinstance(response, dict):\n'
        '        return len(response.get("results", []))\n'
        '    return len(response)\n',
        encoding="utf-8",
    )
    (core / "probe.py").write_text(
        "import memory_core\nimport json,os,sys,urllib.request\n"
        "memory_core.capture = lambda body, timeout: {'body': body, 'timeout': timeout}\n"
        "batch = memory_core.send('packet-one', 0, {}, [])\n"
        "again = memory_core.send('packet-one', 0, {}, [])\n"
        "other = memory_core.send('packet-one', 1, {}, [])\n"
        "count = memory_core._result_count({'result_count': 5, 'results': [{}]})\n"
        "print(json.dumps({'count': count, 'batch': batch, 'stable': batch == again, 'distinct': batch != other, "
        "'url': os.environ.get('MEM0_OSS_MCP_URL'), "
        "'key_loaded': os.environ.get('MEM0_API_KEY') == 'fixture-client-key', "
        "'scope': os.environ.get('MEM0_CODE_SEARCH_SCOPE'), "
        "'telemetry': os.environ.get('MEM0_TELEMETRY'), "
        "'data_dir': os.environ.get('MEM0_CODE_DATA_DIR'), "
        "'adapter': urllib.request.urlopen.__module__, 'args': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    env_file = tmp_path / "credential.env"
    env_file.write_text("MEM0_OSS_MCP_TOKEN=fixture-client-key\n", encoding="utf-8")
    marketplace = tmp_path / "marketplace with spaces"
    codex_dir = tmp_path / "codex"

    subprocess.run([
        sys.executable, str(INSTALLER), "--url", "https://oss.example.test/mcp",
        "--name", "mem0", "--with-hooks", "--upstream-plugin-dir", str(upstream),
        *(["--env-file", str(env_file)] if transport == "stdio" else []),
        "--marketplace-root", str(marketplace),
        "--codex-dir", str(codex_dir), "--no-enable-codex-hooks",
    ], check=True, capture_output=True, text=True)
    plugin = marketplace / "plugins" / "mem0"
    server = json.loads((plugin / ".mcp.json").read_text())["mcpServers"]["mem0"]
    if transport == "http":
        assert set(server) == {"url", "bearer_token_env_var"}
    else:
        assert server["env"]["MEM0_CODE_DATA_DIR"] == str(codex_dir / "mem0-oss-data" / "mem0")
    environment = {**os.environ, "MEM0_OSS_MCP_TOKEN": "fixture-client-key"}
    hook_config = json.loads((codex_dir / "hooks.json").read_text())
    command = hook_config["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    hook = subprocess.run(command, shell=True, check=True, capture_output=True, text=True, env=environment)
    result = json.loads(hook.stdout)

    assert result["url"] == "https://oss.example.test/mcp"
    assert result["key_loaded"] is True
    assert result["scope"] == "mine"
    assert result["telemetry"] == "false"
    assert result["adapter"] == "mem0_oss_adapter"
    assert result["stable"] is True
    assert result["count"] == 5
    assert result["distinct"] is True
    assert result["batch"]["timeout"] == 90
    assert result["batch"]["body"]["idempotency_key"].startswith("codex-")
    assert result["args"] == ["--data", str(codex_dir / "mem0-oss-data" / "mem0")]
    assert "hooks" not in json.loads((plugin / ".codex-plugin" / "plugin.json").read_text())

    standalone = subprocess.run(
        [sys.executable, str(plugin / "core" / "probe.py")],
        check=True, capture_output=True, text=True, env=environment,
    )
    assert json.loads(standalone.stdout)["key_loaded"] is True
    assert json.loads(standalone.stdout)["adapter"] == "mem0_oss_adapter"
    assert json.loads(standalone.stdout)["data_dir"] == str(codex_dir / "mem0-oss-data" / "mem0")

    dual_env = {**environment, "MEM0_OSS_EXTRACTION_MODE": "dual"}
    dual_hook = subprocess.run(command, shell=True, check=True, capture_output=True, text=True, env=dual_env)
    dual_result = json.loads(dual_hook.stdout)
    assert dual_result["batch"]["body"]["extraction_mode"] == "dual"
    assert dual_result["batch"]["body"]["idempotency_key"].startswith("codex-")


def test_native_codex_hook_defaults_and_env_overrides(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream" / "integrations" / "codex-plugin"
    write_json(upstream / ".codex-plugin" / "plugin.json", {
        "name": "mem0", "version": "0.3.3", "skills": "./skills/",
        "hooks": "./hooks/hooks.json", "mcpServers": "./.mcp.json",
    })
    write_json(upstream / "hooks" / "hooks.json", {
        "hooks": {
            "SessionStart": [{
                "matcher": "startup|resume|clear|compact",
                "hooks": [{"type": "command", "command": 'python3 "${PLUGIN_ROOT}/core/probe.py" session-start --data "${PLUGIN_DATA}"'}],
            }],
            "UserPromptSubmit": [{
                "hooks": [{"type": "command", "command": 'python3 "${PLUGIN_ROOT}/core/probe.py" user-prompt --data "${PLUGIN_DATA}"'}],
            }],
            "Stop": [{
                "hooks": [{"type": "command", "command": 'python3 "${PLUGIN_ROOT}/core/probe.py" stop --data "${PLUGIN_DATA}"'}],
            }],
            "PreCompact": [{
                "hooks": [{"type": "command", "command": 'python3 "${PLUGIN_ROOT}/core/probe.py" flush --reason pre-compact --data "${PLUGIN_DATA}"'}],
            }],
            "SessionEnd": [{
                "hooks": [{"type": "command", "command": 'python3 "${PLUGIN_ROOT}/core/probe.py" flush --reason session-end --data "${PLUGIN_DATA}"'}],
            }],
        }
    })
    core = upstream / "core"
    core.mkdir()
    (core / "memory_core.py").write_text(
        'from __future__ import annotations\n'
        'def send(packet_id, index, body, messages):\n'
        '    return capture(\n                {**body, "messages": messages},\n                15,\n    )\n'
        'def _result_count(response: dict[str, Any] | list[Any]) -> int:\n'
        '    if isinstance(response, dict):\n'
        '        return len(response.get("results", []))\n'
        '    return len(response)\n',
        encoding="utf-8",
    )
    (core / "probe.py").write_text(
        "import json, os, sys\n"
        "import memory_core\n"
        "print(json.dumps({\n"
        "    'min_query_chars': os.environ.get('MEM0_CODE_MIN_QUERY_CHARS'),\n"
        "    'idle_flush_seconds': os.environ.get('MEM0_CODE_IDLE_FLUSH_SECONDS'),\n"
        "    'args': sys.argv[1:],\n"
        "}))\n",
        encoding="utf-8",
    )
    marketplace = tmp_path / "marketplace"
    codex_dir = tmp_path / "codex"
    install_cmd = [
        sys.executable, str(INSTALLER), "--url", "https://oss.example.test/mcp",
        "--name", "mem0", "--with-hooks", "--upstream-plugin-dir", str(upstream),
        "--marketplace-root", str(marketplace),
        "--codex-dir", str(codex_dir), "--no-enable-codex-hooks",
    ]
    subprocess.run(install_cmd, check=True, capture_output=True, text=True)
    subprocess.run(install_cmd, check=True, capture_output=True, text=True)

    plugin = marketplace / "plugins" / "mem0"
    for config_path in (plugin / "hooks" / "hooks.json", codex_dir / "hooks.json"):
        hooks = json.loads(config_path.read_text(encoding="utf-8"))["hooks"]
        prompt_cmd = hooks["UserPromptSubmit"][0]["hooks"][0]["command"]
        stop_cmd = hooks["Stop"][0]["hooks"][0]["command"]
        pre_compact_cmd = hooks["PreCompact"][0]["hooks"][0]["command"]
        session_end_cmd = hooks["SessionEnd"][0]["hooks"][0]["command"]

        assert "MEM0_CODE_MIN_QUERY_CHARS" not in prompt_cmd
        assert "MEM0_CODE_IDLE_FLUSH_SECONDS" not in prompt_cmd
        assert "MEM0_CODE_IDLE_FLUSH_SECONDS" not in stop_cmd
        assert "MEM0_CODE_MIN_QUERY_CHARS" not in stop_cmd
        assert "--reason pre-compact" in pre_compact_cmd
        assert "MEM0_CODE_MIN_QUERY_CHARS" not in pre_compact_cmd
        assert "MEM0_CODE_IDLE_FLUSH_SECONDS" not in pre_compact_cmd
        assert "--reason session-end" in session_end_cmd
        assert "MEM0_CODE_MIN_QUERY_CHARS" not in session_end_cmd
        assert "MEM0_CODE_IDLE_FLUSH_SECONDS" not in session_end_cmd

    installed_hooks = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"MEM0_CODE_MIN_QUERY_CHARS", "MEM0_CODE_IDLE_FLUSH_SECONDS"}
    }
    clean_env["MEM0_OSS_MCP_TOKEN"] = "fixture-client-key"
    clean_env["HOME"] = str(tmp_path / "home")
    workspace = tmp_path / "home" / "workspace"
    workspace.mkdir(parents=True)

    def run_hook(event: str, extra_env: dict[str, str] | None = None) -> dict:
        cmd = installed_hooks[event][0]["hooks"][0]["command"]
        env = {**clean_env, **(extra_env or {})}
        result = subprocess.run(cmd, shell=True, cwd=workspace, check=True, capture_output=True, text=True, env=env)
        return json.loads(result.stdout)

    assert run_hook("UserPromptSubmit")["min_query_chars"] == "30"
    assert run_hook("Stop")["idle_flush_seconds"] == "900"
    assert run_hook("UserPromptSubmit", {"MEM0_CODE_MIN_QUERY_CHARS": ""})["min_query_chars"] == "30"
    assert run_hook("Stop", {"MEM0_CODE_IDLE_FLUSH_SECONDS": ""})["idle_flush_seconds"] == "900"
    (workspace / ".mem0.config.json").write_text(
        json.dumps({"min_query_chars": 22, "idle_flush_seconds": 300}),
        encoding="utf-8",
    )
    assert run_hook("UserPromptSubmit")["min_query_chars"] == "22"
    assert run_hook("Stop")["idle_flush_seconds"] == "300"
    assert run_hook("UserPromptSubmit", {"MEM0_CODE_MIN_QUERY_CHARS": "12"})["min_query_chars"] == "12"
    assert run_hook("Stop", {"MEM0_CODE_IDLE_FLUSH_SECONDS": "0"})["idle_flush_seconds"] == "0"
    assert run_hook("Stop", {"MEM0_CODE_IDLE_FLUSH_SECONDS": "120"})["idle_flush_seconds"] == "120"

    expected_data = str(codex_dir / "mem0-oss-data" / "mem0")
    assert run_hook("PreCompact")["args"] == ["flush", "--reason", "pre-compact", "--data", expected_data]
    assert run_hook("SessionEnd")["args"] == ["flush", "--reason", "session-end", "--data", expected_data]

    direct_default = subprocess.run(
        [sys.executable, str(plugin / "core" / "probe.py")],
        cwd=tmp_path, check=True, capture_output=True, text=True, env=clean_env,
    )
    direct_default_json = json.loads(direct_default.stdout)
    assert direct_default_json["min_query_chars"] == "30"
    assert direct_default_json["idle_flush_seconds"] == "900"

    direct_override = subprocess.run(
        [sys.executable, str(plugin / "core" / "probe.py")],
        cwd=tmp_path, check=True, capture_output=True, text=True,
        env={**clean_env, "MEM0_CODE_MIN_QUERY_CHARS": "12", "MEM0_CODE_IDLE_FLUSH_SECONDS": "0"},
    )
    direct_override_json = json.loads(direct_override.stdout)
    assert direct_override_json["min_query_chars"] == "12"
    assert direct_override_json["idle_flush_seconds"] == "0"
