#!/usr/bin/env python3
"""Proxy stdio MCP JSON-RPC messages to a Mem0 OSS HTTP MCP endpoint.

Codex Desktop does not reliably inherit custom shell environment variables.
Generated plugins can run this stdio bridge instead of configuring the HTTP
MCP endpoint directly. The bridge reads the bearer token from MEM0_OSS_ENV_FILE
and forwards each JSON-RPC message to MEM0_OSS_MCP_URL, while enforcing
workspace-layered configuration (.mem0.config.json > connection.json).
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import ModuleType
from typing import Any


DEFAULT_TOKEN_ENV_VAR = "MEM0_OSS_MCP_TOKEN"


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


def parse_dotenv_value(value: str) -> str:
    try:
        parts = shlex.split(value.strip(), comments=False, posix=True)
    except ValueError:
        return ""
    return parts[0] if parts else ""


def read_dotenv(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path:
        return values
    env_path = Path(path).expanduser()
    if not env_path.is_file():
        return values
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = parse_dotenv_value(value)
    return values


def resolve_token() -> str:
    token_env_var = os.environ.get("MEM0_OSS_MCP_TOKEN_ENV_VAR", DEFAULT_TOKEN_ENV_VAR)
    dotenv = read_dotenv(os.environ.get("MEM0_OSS_ENV_FILE", ""))

    value = os.environ.get(token_env_var, "").strip()
    if value:
        return value
    value = dotenv.get(token_env_var, "").strip()
    if value:
        return value

    if token_env_var != DEFAULT_TOKEN_ENV_VAR:
        value = os.environ.get(DEFAULT_TOKEN_ENV_VAR, "").strip()
        if value:
            return value
        value = dotenv.get(DEFAULT_TOKEN_ENV_VAR, "").strip()
        if value:
            return value

    value = dotenv.get("MEM0_API_KEY", "").strip()
    if value:
        return value
    value = os.environ.get("MEM0_API_KEY", "").strip()
    if value:
        return value
    return ""


def error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": code,
            "message": message,
        },
    }


def response_messages(raw: bytes) -> list[str]:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return []
    if text.startswith("{") or text.startswith("["):
        return [text]

    messages: list[str] = []
    for event in text.split("\n\n"):
        data_lines = []
        for line in event.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            continue
        data = "\n".join(data_lines).strip()
        if data and data != "[DONE]":
            messages.append(data)
    return messages


def _resolve_call_config() -> Any:
    config_path = os.environ.get("MEM0_OSS_CLIENT_CONFIG", "").strip()
    return layered_config.resolve_workspace_config(
        cwd=os.getcwd(),
        connection_path=config_path or None,
    )


def _prepare_tool_call(
    message: dict[str, Any], config: Any
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
    if message.get("method") != "tools/call":
        return message, None, {}
    params = message.get("params")
    if not isinstance(params, dict):
        return message, None, {}
    name = params.get("name")
    if name not in {"add_memory", "search_memories", "get_memories", "list_entities"}:
        return message, None, {}

    raw_args = params.get("arguments")
    args = dict(raw_args) if isinstance(raw_args, dict) else {}
    search_meta: dict[str, Any] = {}

    if name == "add_memory":
        metadata = args.get("metadata")
        has_meta_app_id = isinstance(metadata, dict) and bool(metadata.get("app_id"))
        if config.app_id and args.get("app_id") is None and not has_meta_app_id:
            args["app_id"] = config.app_id
        if config.agent_id and ("agent_id" not in args or args["agent_id"] is None):
            args["agent_id"] = config.agent_id
        if config.user_id and ("user_id" not in args or args["user_id"] is None):
            args["user_id"] = config.user_id

        filtered_args, filtered_count = layered_config.filter_add_memory_args(
            args, config.write_filter_regex
        )
        if filtered_args is None:
            skip_payload = {
                "event_id": None,
                "status": "SKIPPED",
                "skipped": True,
                "reason": "write_filter_regex",
                "filtered_count": filtered_count,
            }
            skip_envelope = {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(skip_payload, separators=(",", ":")),
                        }
                    ]
                },
            }
            return message, skip_envelope, {}
        args = filtered_args

    elif name == "search_memories":
        filters = args.get("filters")
        if (
            config.app_id
            and ("app_id" not in args or args["app_id"] is None)
            and not layered_config.filter_contains_key(filters, "app_id")
        ):
            args["app_id"] = config.app_id
        if (
            config.agent_id
            and ("agent_id" not in args or args["agent_id"] is None)
            and not layered_config.filter_contains_key(filters, "agent_id")
        ):
            args["agent_id"] = config.agent_id
        has_explicit_limit = any(
            args.get(key) is not None for key in ("top_k", "topK", "limit")
        )
        if not has_explicit_limit and config.recall.limit is not None:
            args["top_k"] = config.recall.limit
        search_meta = {
            "apply_recall": config.recall.is_configured,
            "recall": config.recall,
            "effective_limit": None if has_explicit_limit else config.recall.limit,
        }

    elif name == "get_memories":
        filters = args.get("filters")
        if (
            config.app_id
            and ("app_id" not in args or args["app_id"] is None)
            and not layered_config.filter_contains_key(filters, "app_id")
        ):
            args["app_id"] = config.app_id
        if (
            config.agent_id
            and ("agent_id" not in args or args["agent_id"] is None)
            and not layered_config.filter_contains_key(filters, "agent_id")
        ):
            args["agent_id"] = config.agent_id

    elif name == "list_entities":
        if config.app_id and ("app_id" not in args or args["app_id"] is None):
            args["app_id"] = config.app_id

    updated = {**message, "params": {**params, "arguments": args}}
    return updated, None, search_meta


def _shape_tool_response(raw_response: str, search_meta: dict[str, Any]) -> str:
    if not search_meta.get("apply_recall"):
        return raw_response
    try:
        envelope = json.loads(raw_response)
    except json.JSONDecodeError:
        return raw_response
    if not isinstance(envelope, dict):
        return raw_response
    result = envelope.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        return raw_response
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return raw_response
    first = content[0]
    if not isinstance(first, dict) or not isinstance(first.get("text"), str):
        return raw_response
    try:
        payload = json.loads(first["text"])
    except json.JSONDecodeError:
        return raw_response
    shaped = layered_config.apply_recall_to_search_result(
        payload,
        search_meta["recall"],
        effective_limit=search_meta.get("effective_limit"),
    )
    updated_first = {**first, "text": json.dumps(shaped)}
    updated_envelope = {
        **envelope,
        "result": {**result, "content": [updated_first, *content[1:]]},
    }
    return json.dumps(updated_envelope, separators=(",", ":"))


def proxy_message(message: dict[str, Any], url: str, token: str) -> list[str]:
    payload = json.dumps(message).encode("utf-8")
    request = urllib.request.Request(
        url.rstrip("/"),
        data=payload,
        method="POST",
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return response_messages(response.read())


def emit(message: dict[str, Any] | str) -> None:
    if isinstance(message, str):
        print(message, flush=True)
    else:
        print(json.dumps(message, separators=(",", ":")), flush=True)


def handle_message(message: dict[str, Any], url: str, token: str, output_lock: threading.Lock) -> None:
    request_id = message.get("id")
    if not url:
        if request_id is not None:
            with output_lock:
                emit(error_response(request_id, -32000, "MEM0_OSS_MCP_URL is not set"))
        return
    if not token:
        if request_id is not None:
            with output_lock:
                emit(error_response(request_id, -32001, "Mem0 OSS MCP token is not set"))
        return

    search_meta: dict[str, Any] = {}
    if message.get("method") == "tools/call":
        config = _resolve_call_config()
        message, short_circuit, search_meta = _prepare_tool_call(message, config)
        if short_circuit is not None:
            if request_id is not None:
                with output_lock:
                    emit(short_circuit)
            return

    try:
        responses = proxy_message(message, url, token)
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        if request_id is not None:
            with output_lock:
                emit(error_response(request_id, -32002, f"Mem0 OSS MCP proxy failed: {exc}"))
        return

    with output_lock:
        for response in responses:
            emit(_shape_tool_response(response, search_meta))


def main() -> int:
    url = os.environ.get("MEM0_OSS_MCP_URL", "").strip()
    token = resolve_token()
    output_lock = threading.Lock()
    workers: list[threading.Thread] = []

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            print("mem0 stdio bridge received invalid JSON", file=sys.stderr, flush=True)
            continue
        if not isinstance(message, dict):
            print("mem0 stdio bridge received non-object JSON-RPC message", file=sys.stderr, flush=True)
            continue

        worker = threading.Thread(target=handle_message, args=(message, url, token, output_lock))
        worker.start()
        workers.append(worker)

    for worker in workers:
        worker.join()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
