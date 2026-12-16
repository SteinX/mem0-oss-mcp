"""Load the generated Devin plugin's private OSS connection in every worker."""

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

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / ".mem0-oss-runtime.json").read_text(encoding="utf-8"))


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

# Connection selection belongs to this local plugin, not another installed
# client's environment. Credentials themselves stay outside the package.
os.environ["MEM0_OSS_MCP_URL"] = CONFIG["url"]
os.environ["MEM0_OSS_MCP_TOKEN_ENV_VAR"] = CONFIG["token_env_var"]
os.environ["MEM0_OSS_ENV_FILE"] = CONFIG.get("env_file", "")
os.environ["MEM0_CODE_DATA_DIR"] = CONFIG["data_dir"]
# This virtual URL is intercepted by the shared adapter; network requests use
# CONFIG["url"]. Do not inherit a hosted/custom API URL that bypasses the shim.
os.environ["MEM0_API_URL"] = f"https://{mem0_oss_adapter.MEM0_PLATFORM_HOST}"
os.environ["MEM0_TELEMETRY"] = "false"
os.environ.setdefault("MEM0_CODE_SEARCH_SCOPE", "mine")
os.environ.setdefault("MEM0_CODE_AUTO_FLUSH", str(CONFIG["auto_capture"]).lower())
os.environ.setdefault("MEM0_OSS_EXTRACTION_MODE", str(CONFIG.get("extraction_mode", "single")))
if CONFIG.get("user_id"):
    os.environ["MEM0_CODE_USER_ID"] = CONFIG["user_id"]


def resolve_token() -> str:
    """Never borrow a hosted key or another client's default credential."""
    name = CONFIG["token_env_var"]
    env_file = CONFIG.get("env_file")
    if env_file:
        return mem0_oss_adapter.read_dotenv(env_file).get(name, "").strip()
    return os.environ.get(name, "").strip()


mem0_oss_adapter.resolve_token = resolve_token


def capture_enabled() -> bool:
    return os.environ.get("MEM0_CODE_AUTO_FLUSH", "false").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def resolve_workspace_config(cwd: str | None = None) -> Any:
    effective_cwd = cwd.strip() if isinstance(cwd, str) and cwd.strip() else os.getcwd()
    return layered_config.resolve_workspace_config(cwd=effective_cwd)


def apply_workspace_config(cwd: str | None = None) -> Any:
    config = resolve_workspace_config(cwd)
    layered_config.apply_config_to_env(config, os.environ, include_hook_env=False)
    core = sys.modules.get("memory_core")
    if core is not None and hasattr(core, "_resolve_repo_cached"):
        core._resolve_repo_cached.cache_clear()
    return config


def configured_app_id(cwd: str | None = None) -> str | None:
    return resolve_workspace_config(cwd).app_id


def configured_agent_id(cwd: str | None = None) -> str | None:
    return resolve_workspace_config(cwd).agent_id


def auto_flush_enabled(cwd: str | None = None) -> bool:
    if not resolve_workspace_config(cwd).auto_flush:
        return False
    return capture_enabled()


def should_skip_flush_worker(reason: str, cwd: str | None = None) -> bool:
    del reason, cwd
    return False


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


def extraction_mode() -> str:
    return os.environ.get("MEM0_OSS_EXTRACTION_MODE", "single").strip().lower()


def batch_options(packet_id: str, index: int) -> dict[str, str]:
    digest = hashlib.sha256(f"{packet_id}:{index}".encode()).hexdigest()
    if extraction_mode() == "dual":
        # Dual children always need the stable key so retries dedupe both writes.
        return {"idempotency_key": f"devin-{digest}", "extraction_mode": "dual"}
    if not CONFIG["durable_writes"]:
        return {}
    return {"idempotency_key": f"devin-{digest}"}
