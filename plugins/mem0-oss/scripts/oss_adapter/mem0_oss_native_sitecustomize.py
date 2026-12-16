from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import mem0_oss_adapter


def _load_layered_config() -> ModuleType:
    if "layered_config" in sys.modules:
        return sys.modules["layered_config"]
    try:
        import layered_config as module  # type: ignore[import-not-found]

        return module
    except ImportError:
        here = Path(__file__).resolve()
        candidates = [here.parent / "layered_config.py"]
        for parent in here.parents:
            candidates.append(parent / "src" / "mem0_oss_mcp" / "layered_config.py")
        for candidate in candidates:
            if candidate.is_file():
                spec = importlib.util.spec_from_file_location("layered_config", candidate)
                if spec is not None and spec.loader is not None:
                    module = importlib.util.module_from_spec(spec)
                    sys.modules["layered_config"] = module
                    spec.loader.exec_module(module)
                    return module
        raise


layered_config = _load_layered_config()

manifest = Path(__file__).resolve().parent.parent / ".mcp.json"
runtime_path = manifest.parent / ".mem0-oss-runtime.json"
if runtime_path.is_file():
    data_dir = json.loads(runtime_path.read_text(encoding="utf-8"))["data_dir"]
    os.environ.setdefault("MEM0_CODE_DATA_DIR", data_dir)
configuration = json.loads(manifest.read_text(encoding="utf-8"))
for server in configuration["mcpServers"].values():
    environment = server.get("env", {})
    if server.get("url"):
        environment = {
            **environment,
            "MEM0_OSS_MCP_URL": server["url"],
            "MEM0_OSS_MCP_TOKEN_ENV_VAR": server.get(
                "bearer_token_env_var", "MEM0_OSS_MCP_TOKEN"
            ),
        }
    if "MEM0_OSS_MCP_URL" in environment:
        for name in (
            "MEM0_OSS_MCP_URL",
            "MEM0_OSS_MCP_TOKEN_ENV_VAR",
            "MEM0_OSS_ENV_FILE",
            "MEM0_CODE_DATA_DIR",
            "MEM0_OSS_EXTRACTION_MODE",
        ):
            if name in environment:
                os.environ.setdefault(name, environment[name])
        break

token = mem0_oss_adapter.resolve_token()
if token:
    os.environ["MEM0_API_KEY"] = token
os.environ["MEM0_API_URL"] = "https://api.mem0.ai"
os.environ["MEM0_TELEMETRY"] = "false"
os.environ.setdefault("MEM0_CODE_SEARCH_SCOPE", "mine")


def _connection_config_path() -> Path | None:
    raw = os.environ.get("MEM0_OSS_CLIENT_CONFIG", "").strip()
    if raw:
        return Path(raw).expanduser()
    try:
        import release_config  # type: ignore[import-not-found]

        candidate = release_config.resolve_codex_config_path()
        return candidate if candidate.is_file() else None
    except ImportError:
        return None


def resolve_workspace_config(cwd: str | None = None) -> Any:
    effective_cwd = cwd.strip() if isinstance(cwd, str) and cwd.strip() else os.getcwd()
    return layered_config.resolve_workspace_config(
        cwd=effective_cwd,
        connection_path=_connection_config_path(),
    )


def apply_workspace_config(cwd: str | None = None) -> Any:
    config = resolve_workspace_config(cwd)
    layered_config.apply_config_to_env(config, os.environ, include_hook_env=True)
    core = sys.modules.get("memory_core")
    if core is not None and hasattr(core, "_resolve_repo_cached"):
        core._resolve_repo_cached.cache_clear()
    return config


def configured_app_id(cwd: str | None = None) -> str | None:
    return resolve_workspace_config(cwd).app_id


def configured_agent_id(cwd: str | None = None) -> str | None:
    return resolve_workspace_config(cwd).agent_id


def auto_flush_enabled(cwd: str | None = None) -> bool:
    return bool(resolve_workspace_config(cwd).auto_flush)


def should_skip_flush_worker(reason: str, cwd: str | None = None) -> bool:
    return reason in {"periodic", "idle", "pre-compact", "session-end"} and not auto_flush_enabled(cwd)


def recall_limit(default: int, cwd: str | None = None) -> int:
    limit = resolve_workspace_config(cwd).recall.limit
    return limit if limit is not None else default


def shape_recall_memories(
    memories: list[dict[str, Any]], cwd: str | None = None
) -> list[dict[str, Any]]:
    recall = resolve_workspace_config(cwd).recall
    return layered_config.shape_recall_memories(memories, recall)


def filter_write_messages(
    messages: list[dict[str, Any]], cwd: str | None = None
) -> list[dict[str, Any]]:
    patterns = resolve_workspace_config(cwd).write_filter_regex
    kept, _ = layered_config.filter_write_messages(messages, patterns)
    return kept


apply_workspace_config(None)


def stable_batch_key(packet_id: str, index: int) -> str:
    return "codex-" + hashlib.sha256(f"{packet_id}:{index}".encode()).hexdigest()


def batch_options(packet_id: str, index: int) -> dict[str, str]:
    options = {"idempotency_key": stable_batch_key(packet_id, index)}
    if os.environ.get("MEM0_OSS_EXTRACTION_MODE", "single").strip().lower() == "dual":
        options["extraction_mode"] = "dual"
    return options
