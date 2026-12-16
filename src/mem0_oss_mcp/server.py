from __future__ import annotations

import json
import hashlib
import os
import sys
import threading
import time
import uuid
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone
from http import HTTPStatus
from http.server import (
    BaseHTTPRequestHandler,
    ThreadingHTTPServer as _ThreadingHTTPServer,
)
from typing import Any
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__, layered_config
from .auth import (
    AuthConfigurationError,
    AuthUnavailable,
    McpAuthenticator,
    Unauthorized,
)
from .caller_context import (
    CALLER_CONTEXT_HEADER,
    bind_http_principal,
    current_http_principal,
    encode_current_caller_context,
)


JSON = dict[str, Any]
DEFAULT_LIST_FETCH_LIMIT = 5000
DEFAULT_BACKEND_LIST_RETRY_LIMIT = 1000
_MAX_MCP_REQUEST_BYTES = 1024 * 1024
_MAX_CONCURRENT_REQUESTS = 64
_MAX_MCP_BATCH_ITEMS = 64


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self,
        req,
        fp,
        code,
        msg,
        headers,
        newurl,
    ):
        return None


def _open_no_redirect(request: Request, *, timeout: float):
    return build_opener(_NoRedirectHandler()).open(
        request,
        timeout=timeout,
    )


class ThreadingHTTPServer(_ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = _MAX_CONCURRENT_REQUESTS

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._request_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            self.close_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


def _read_backend_list_fetch_limit(list_fetch_limit: int) -> int:
    raw = os.environ.get("MEM0_OSS_BACKEND_LIST_FETCH_LIMIT")
    if raw is not None:
        return int(raw)
    raw = os.environ.get("MEM0_OSS_MEMORIES_TOP_K_LIMIT")
    if raw is not None:
        return int(raw)
    return list_fetch_limit


class BackendError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(body)
        self.status = status
        self.body = body


class Config:
    extraction_mode = os.environ.get("MEM0_OSS_EXTRACTION_MODE", "single")
    base_url = os.environ.get("MEM0_OSS_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("MEM0_OSS_API_KEY", "")
    host = os.environ.get("MEM0_OSS_MCP_HOST", "0.0.0.0")
    port = int(os.environ.get("MEM0_OSS_MCP_PORT", "8080"))
    token = os.environ.get("MEM0_OSS_MCP_TOKEN", "")
    authenticator: McpAuthenticator | None = None
    timeout = float(os.environ.get("MEM0_OSS_TIMEOUT", "30"))
    default_user_id = os.environ.get(
        "MEM0_OSS_DEFAULT_USER_ID", os.environ.get("USER", "codex")
    )
    default_app_id = os.environ.get("MEM0_OSS_DEFAULT_APP_ID", "default")
    list_fetch_limit = int(
        os.environ.get("MEM0_OSS_LIST_FETCH_LIMIT", str(DEFAULT_LIST_FETCH_LIMIT))
    )
    backend_list_fetch_limit = _read_backend_list_fetch_limit(list_fetch_limit)
    backend_list_retry_limit = int(
        os.environ.get(
            "MEM0_OSS_BACKEND_LIST_RETRY_LIMIT", str(DEFAULT_BACKEND_LIST_RETRY_LIMIT)
        )
    )
    sidecar_base_url = os.environ.get("MEM0_SIDECAR_BASE_URL", "").rstrip("/")
    sidecar_project_id = os.environ.get("MEM0_SIDECAR_PROJECT_ID", "default")
    sidecar_api_key = os.environ.get("MEM0_SIDECAR_API_KEY", "")
    sidecar_required = os.environ.get("MEM0_SIDECAR_REQUIRED", "false").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    sidecar_instance_id = os.environ.get(
        "MEM0_SIDECAR_INSTANCE_ID", f"mem0-oss-mcp-{uuid.uuid4()}"
    )
    sidecar_heartbeat_interval_seconds = float(
        os.environ.get("MEM0_SIDECAR_HEARTBEAT_INTERVAL_SECONDS", "300")
    )


EVENTS: dict[str, JSON] = {}
_LIST_LIMIT_SUPPORT: dict[tuple[str, object], bool] = {}
_sidecar_healthy = threading.Event()


def _can_read_event(event: JSON) -> bool:
    principal = current_http_principal()
    if principal is None or principal.mechanism == "disabled":
        return True
    match event.get("channel"):  # noqa: MATCH_OK -- stored JSON is an open boundary.
        case {"transport": "mcp", "credential_kind": kind, "credential_id": credential_id}:
            return (
                kind == principal.credential_kind
                and credential_id == principal.credential_id
                and (kind != "core_api_key" or credential_id is not None)
            )
        case _:
            return False


def _json_default(value: Any) -> str:
    return str(value)


def _backend(
    method: str, path: str, body: JSON | None = None, query: JSON | None = None
) -> Any:
    if not Config.base_url:
        raise BackendError(500, "MEM0_OSS_BASE_URL is not set")
    if not Config.api_key:
        raise BackendError(500, "MEM0_OSS_API_KEY is not set")

    url = f"{Config.base_url}{path}"
    if query:
        clean = {k: v for k, v in query.items() if v is not None}
        if clean:
            url += "?" + urlencode(clean, doseq=True)

    data = None
    headers = {"X-API-Key": Config.api_key, "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = Request(url, data=data, headers=headers, method=method)
    try:
        with _open_no_redirect(req, timeout=Config.timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except HTTPError as exc:
        raise BackendError(exc.code, exc.read().decode("utf-8") or exc.reason) from exc
    except URLError as exc:
        raise BackendError(502, str(exc.reason)) from exc


def _sidecar_backend(
    method: str,
    path: str,
    body: JSON | None = None,
    query: JSON | None = None,
    *,
    idempotency_key: str | None = None,
) -> Any:
    if not Config.sidecar_base_url:
        raise BackendError(500, "MEM0_SIDECAR_BASE_URL is not set")

    url = f"{Config.sidecar_base_url}{path}"
    if query:
        clean = {key: value for key, value in query.items() if value is not None}
        if clean:
            url += "?" + urlencode(clean, doseq=True)

    data = None
    headers = {"Accept": "application/json"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    if Config.sidecar_api_key:
        headers["X-API-Key"] = Config.sidecar_api_key
        caller_context = encode_current_caller_context()
        operator_event_read = (
            method == "GET" and path.startswith("/v1/event/")
        ) or (method == "POST" and path == "/v1/events/query")
        if caller_context is not None and not operator_event_read:
            headers[CALLER_CONTEXT_HEADER] = caller_context
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = Request(url, data=data, headers=headers, method=method)
    try:
        with _open_no_redirect(request, timeout=Config.timeout) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except HTTPError as exc:
        raise BackendError(
            exc.code,
            exc.read().decode("utf-8") or exc.reason,
        ) from exc
    except URLError as exc:
        raise BackendError(502, str(exc.reason)) from exc


def _uses_sidecar() -> bool:
    return bool(Config.sidecar_base_url)


def _send_sidecar_heartbeat() -> Any:
    return _sidecar_backend(
        "POST",
        (
            f"/v1/projects/{quote(Config.sidecar_project_id, safe='')}"
            "/capabilities/bridge-routing/heartbeat"
        ),
        {
            "instance_id": Config.sidecar_instance_id,
            "bridge_version": __version__,
            "routes_reads": True,
            "routes_writes": True,
        },
    )


def _heartbeat_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            _send_sidecar_heartbeat()
            _sidecar_healthy.set()
        except Exception as exc:
            _sidecar_healthy.clear()
            print(
                f"sidecar capability heartbeat failed: {type(exc).__name__}",
                file=sys.stderr,
            )
        stop.wait(max(Config.sidecar_heartbeat_interval_seconds, 30.0))


def _first(mapping: JSON, *keys: str) -> Any:
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return value
    return None


def _filter_values(filters: Any) -> JSON:
    values: JSON = {}

    def walk(obj: Any) -> None:
        if isinstance(obj, list):
            for item in obj:
                walk(item)
            return
        if not isinstance(obj, dict):
            return
        for key, value in obj.items():
            if key in {"AND", "OR"}:
                walk(value)
            elif key == "metadata" and isinstance(value, dict):
                for meta_key, meta_value in value.items():
                    values.setdefault(meta_key, meta_value)
            elif key in {"user_id", "agent_id", "run_id", "app_id", "type"}:
                if isinstance(value, dict) and set(value) == {"eq"}:
                    values.setdefault(key, value["eq"])
                else:
                    values.setdefault(key, value)
            elif isinstance(value, dict) and "eq" in value:
                values.setdefault(key, value["eq"])

    walk(filters)
    return values


def normalize_filters(filters: Any) -> Any:
    """Flatten platform-style filters to OSS payload filters where possible."""
    if isinstance(filters, list):
        return [normalize_filters(item) for item in filters]
    if not isinstance(filters, dict):
        return filters

    keys = set(filters)
    if keys == {"AND"} and isinstance(filters.get("AND"), list):
        normalized_items = [normalize_filters(item) for item in filters["AND"]]
        merged = _merge_flat_filters(normalized_items)
        return merged if merged is not None else {"AND": normalized_items}

    if (
        keys == {"OR"}
        and isinstance(filters.get("OR"), list)
        and len(filters["OR"]) == 1
    ):
        normalized_item = normalize_filters(filters["OR"][0])
        if isinstance(normalized_item, dict):
            return normalized_item
        return {"OR": [normalized_item]}

    out: JSON = {}
    for key, value in filters.items():
        if key in {"AND", "OR"}:
            out[key] = normalize_filters(value)
        elif key == "metadata" and isinstance(value, dict):
            out.update(value)
        elif isinstance(value, dict) and set(value) == {"eq"}:
            out[key] = value["eq"]
        else:
            out[key] = normalize_filters(value)
    return out


def _merge_flat_filters(items: list[Any]) -> JSON | None:
    merged: JSON = {}
    for item in items:
        if not isinstance(item, dict) or any(
            key in item for key in ("AND", "OR", "NOT")
        ):
            return None
        for key, value in item.items():
            if key in merged and merged[key] != value:
                return None
            merged[key] = value
    return merged


def _sidecar_search_app_id(args: JSON, filters: Any) -> str:
    explicit_app_id = args.get("app_id")
    if explicit_app_id is not None:
        if not isinstance(explicit_app_id, str) or not explicit_app_id:
            raise ValueError("sidecar search requires a single app_id scope")
        return explicit_app_id

    candidates: list[Any] = []

    def collect(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                collect(item)
            return
        if not isinstance(value, dict):
            return
        for key, child in value.items():
            if key == "app_id":
                if isinstance(child, dict) and set(child) == {"eq"}:
                    candidates.append(child["eq"])
                else:
                    candidates.append(child)
            else:
                collect(child)

    collect(filters)
    if not candidates:
        return Config.default_app_id
    if any(not isinstance(value, str) or not value for value in candidates):
        raise ValueError("sidecar search requires a single app_id scope")
    unique = set(candidates)
    if len(unique) != 1:
        raise ValueError("sidecar search requires a single app_id scope")
    return next(iter(unique))


def _memory_metadata(memory: JSON) -> JSON:
    metadata = memory.get("metadata") or memory.get("metadata_") or {}
    return metadata if isinstance(metadata, dict) else {}


def _memory_app_id(memory: JSON) -> Any:
    metadata = _memory_metadata(memory)
    return metadata.get("app_id") or memory.get("app_id")


def _expiration_value(memory: JSON) -> Any:
    if not isinstance(memory, dict):
        return None
    return _memory_metadata(memory).get("expiration_date") or memory.get(
        "expiration_date"
    )


def _is_expired(memory: JSON) -> bool:
    value = _expiration_value(memory)
    if not value:
        return False
    if isinstance(value, datetime):
        expires_at = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return expires_at <= datetime.now(timezone.utc)
    if isinstance(value, date):
        return value < date.today()
    if not isinstance(value, str):
        return False
    raw = value.strip()
    if not raw:
        return False
    try:
        if len(raw) <= 10:
            return date.fromisoformat(raw[:10]) < date.today()
        expires_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= datetime.now(timezone.utc)


def _without_expired(result: Any) -> Any:
    if isinstance(result, list):
        return [memory for memory in result if not _is_expired(memory)]
    if isinstance(result, dict) and isinstance(result.get("results"), list):
        filtered = [memory for memory in result["results"] if not _is_expired(memory)]
        out = dict(result)
        out["results"] = filtered
        if "count" in out:
            out["count"] = len(filtered)
        return out
    return result


def _search_fetch_limit(requested: int) -> int:
    if requested <= 0:
        return requested
    return max(requested * 3, requested + 10)


def _limit_result_count(result: Any, limit: int | None) -> Any:
    if limit is None:
        return result
    if isinstance(result, list):
        return result[:limit]
    if isinstance(result, dict) and isinstance(result.get("results"), list):
        trimmed = result["results"][:limit]
        out = dict(result)
        out["results"] = trimmed
        if "count" in out:
            out["count"] = len(trimmed)
        return out
    return result


def _matches(memory: JSON, values: JSON) -> bool:
    for key, expected in values.items():
        if key == "app_id":
            actual = _memory_app_id(memory)
        elif key == "type":
            actual = _memory_metadata(memory).get("type")
        else:
            actual = memory.get(key)
        if isinstance(expected, dict) and "in" in expected:
            if actual not in expected["in"]:
                return False
        elif expected not in (None, "*") and actual != expected:
            return False
    return True


def _paged(items: list[Any], args: JSON, extra: JSON | None = None) -> JSON:
    page = int(args.get("page") or 1)
    size = int(args.get("page_size") or args.get("pageSize") or len(items) or 100)
    start = max(page - 1, 0) * size
    response = {
        "results": items[start : start + size],
        "count": len(items),
        "page": page,
        "page_size": size,
    }
    if extra:
        response.update(extra)
    return response


def _list_fetch_limit() -> tuple[int, int]:
    requested = int(Config.list_fetch_limit)
    backend_limit = int(Config.backend_list_fetch_limit)
    if requested <= 0:
        return 0, requested
    if backend_limit > 0:
        return min(requested, backend_limit), requested
    return requested, requested


def _backend_honors_list_limit(query: JSON) -> bool:
    cache_key = (Config.base_url, _backend)
    if cache_key in _LIST_LIMIT_SUPPORT:
        return _LIST_LIMIT_SUPPORT[cache_key]

    probe_query = dict(query)
    probe_query["top_k"] = 1
    try:
        probe_result = _backend("GET", "/memories", query=probe_query)
    except BackendError:
        return False

    probe_items = probe_result.get(
        "results", probe_result if isinstance(probe_result, list) else []
    )
    supported = isinstance(probe_items, list) and len(probe_items) <= 1
    _LIST_LIMIT_SUPPORT[cache_key] = supported
    return supported


_SUPPRESS_WORKSPACE_DEFAULTS: ContextVar[bool] = ContextVar(
    "mem0_suppress_workspace_defaults",
    default=False,
)


@contextmanager
def _without_workspace_defaults():
    token = _SUPPRESS_WORKSPACE_DEFAULTS.set(True)
    try:
        yield
    finally:
        _SUPPRESS_WORKSPACE_DEFAULTS.reset(token)


def _active_workspace_config() -> layered_config.WorkspaceConfig:
    if _SUPPRESS_WORKSPACE_DEFAULTS.get():
        return layered_config.WorkspaceConfig()
    config_path = os.environ.get("MEM0_OSS_CLIENT_CONFIG", "").strip()
    return layered_config.resolve_workspace_config(
        cwd=os.getcwd(),
        connection_path=config_path or None,
    )


def add_memory(args: JSON) -> JSON:
    if "extraction_track" in args:
        raise ValueError("extraction_track is internal; use extraction_mode")
    mode = args.get("extraction_mode", Config.extraction_mode)
    if mode not in ("single", "dual"):
        raise ValueError("extraction_mode must be single or dual")
    workspace = _active_workspace_config()
    effective = dict(args)
    metadata = effective.get("metadata")
    has_meta_app_id = isinstance(metadata, dict) and bool(metadata.get("app_id"))
    if workspace.app_id and effective.get("app_id") is None and not has_meta_app_id:
        effective["app_id"] = workspace.app_id
    if workspace.agent_id and (
        "agent_id" not in effective or effective["agent_id"] is None
    ):
        effective["agent_id"] = workspace.agent_id
    if workspace.user_id and (
        "user_id" not in effective or effective["user_id"] is None
    ):
        effective["user_id"] = workspace.user_id
    filtered_args, filtered_count = layered_config.filter_add_memory_args(
        effective, workspace.write_filter_regex
    )
    if filtered_args is None:
        return {
            "event_id": None,
            "status": "SKIPPED",
            "skipped": True,
            "reason": "write_filter_regex",
            "filtered_count": filtered_count,
        }
    if mode == "dual" and filtered_args.get("infer") is True:
        return _add_dual_memory(filtered_args)
    return _add_single_memory(filtered_args)


def _add_dual_memory(args: JSON) -> JSON:
    if not _uses_sidecar():
        raise ValueError("dual extraction requires the durable sidecar backend")
    key = args.get("idempotency_key")
    if not isinstance(key, str) or not 1 <= len(key) <= 128 or any(
        ord(char) < 33 or ord(char) > 126 for char in key
    ):
        raise ValueError("dual extraction requires a stable idempotency_key")
    for field in ("user_id", "agent_id"):
        value = args.get(field)
        if (
            type(value) is not str or not value or len(value) > 256
            or value == "*" or unicodedata.normalize("NFC", value) != value
            or any(char.isspace() or unicodedata.category(char).startswith("C") for char in value)
        ):
            raise ValueError(f"dual extraction requires an explicit portable {field}")
    metadata = dict(args.get("metadata") or {})
    app_id = args.get("app_id") or metadata.get("app_id") or Config.default_app_id
    capabilities = _sidecar_backend(
        "GET", "/v1/extraction-capabilities",
        query={"project_id": Config.sidecar_project_id, "app_id": app_id},
    )
    if capabilities.get("protocol") != "request-profiles-v1" or capabilities.get("dual_extraction_enabled") is not True:
        raise ValueError("dual extraction is not enabled by the Sidecar operator")
    metadata["_mem0_dual_request_fingerprint"] = hashlib.sha256(
        json.dumps(args, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    personal = {**args, "metadata": {**metadata, "memory_track": "personal"}}
    personal.pop("agent_id")
    project = {**args, "metadata": {**metadata, "memory_track": "project"}}
    project.pop("user_id")
    project["idempotency_key"] = "dual-project-" + hashlib.sha256(key.encode()).hexdigest()
    first = _add_single_memory(personal, track="personal")
    try:
        second = _add_single_memory(project, track="project")
    except Exception as exc:
        raise BackendError(
            409, "Dual extraction is incomplete; personal extraction is recorded. "
            "Retry the identical request with the original idempotency_key; "
            "an unresolved upstream outcome may require operator recovery.",
        ) from exc
    event_id = f"dual:{first['event_id']}:{second['event_id']}"
    return {"event_id": event_id, "status": "SUCCEEDED", "events": [first, second]}


def _add_single_memory(args: JSON, *, track: str | None = None) -> JSON:
    idempotency_key = args.get("idempotency_key")
    if idempotency_key is not None:
        if (
            not isinstance(idempotency_key, str)
            or not 1 <= len(idempotency_key) <= 128
            or any(ord(char) < 33 or ord(char) > 126 for char in idempotency_key)
        ):
            raise ValueError("idempotency_key must be visible ASCII of 1-128 characters")
        if not _uses_sidecar():
            raise ValueError("idempotency_key requires the durable sidecar backend")
    text = args.get("text") or args.get("content")
    messages = args.get("messages")
    if not messages:
        if not text:
            raise ValueError("add_memory requires text or messages")
        messages = [{"role": "user", "content": text}]

    metadata = dict(args.get("metadata") or {})
    app_id = args.get("app_id") or metadata.get("app_id") or Config.default_app_id
    metadata.setdefault("app_id", app_id)
    expiration_date = args.get("expiration_date")
    if expiration_date is not None:
        metadata.setdefault("expiration_date", expiration_date)

    body: JSON = {
        "messages": messages,
        "metadata": metadata,
        "user_id": args.get("user_id") or Config.default_user_id,
    }
    if track == "project":
        body.pop("user_id")
    if track is not None:
        body["extraction_track"] = track
    if expiration_date is not None:
        body["expiration_date"] = expiration_date
    for key in ("agent_id", "run_id", "infer", "memory_type", "prompt"):
        if key in args and args[key] is not None:
            body[key] = args[key]

    if _uses_sidecar():
        for field in ("custom_instructions", "agent_custom_instructions", "custom_categories"):
            if field in args and args[field] is not None:
                body[field] = args[field]

    if _uses_sidecar():
        principal = current_http_principal()
        if (
            principal is not None
            and principal.mechanism != "disabled"
            and not Config.sidecar_api_key
        ):
            raise BackendError(
                503, "authenticated Sidecar writes require MEM0_SIDECAR_API_KEY"
            )
        result = _sidecar_backend(
            "POST",
            "/v3/memories/add",
            {
                **body,
                "project_id": Config.sidecar_project_id,
                "app_id": app_id,
            },
            idempotency_key=idempotency_key,
        )
    else:
        result = _backend("POST", "/memories", body)
    sidecar_event = result.get("event", {}) if _uses_sidecar() and isinstance(result, dict) else {}
    principal = current_http_principal()
    channel = sidecar_event.get("channel") if _uses_sidecar() else (
        {"transport": "mcp", "credential_kind": principal.credential_kind,
         "credential_id": principal.credential_id} if principal else None
    )
    if not _can_read_event({"channel": channel}):
        raise BackendError(404, "event not found")
    event_id = str(sidecar_event.get("id") or uuid.uuid4())
    memory_result = result.get("memory", result) if isinstance(result, dict) else {}
    results = memory_result.get("results", []) if isinstance(memory_result, dict) else []
    event = {
        "event_id": event_id,
        "status": "SUCCEEDED",
        "result": result,
        "results": results,
        "result_count": len(results),
        "memory_id": _extract_memory_id(result),
        "created_at": time.time(),
        "channel": channel,
    }
    EVENTS[event_id] = event
    return {"event_id": event_id, "status": "SUCCEEDED"}


def _extract_memory_id(result: Any) -> str | None:
    if isinstance(result, dict):
        if result.get("id"):
            return str(result["id"])
        rows = result.get("results")
        if isinstance(rows, list) and rows:
            first = rows[0]
            if isinstance(first, dict):
                return str(first.get("id") or "") or None
        nested_memory = result.get("memory")
        if isinstance(nested_memory, dict):
            return _extract_memory_id(nested_memory)
    return None


def search_memories(args: JSON) -> Any:
    query = args.get("query")
    if not query:
        raise ValueError("search_memories requires query")

    workspace = _active_workspace_config()
    effective = dict(args)
    raw_filters = effective.get("filters") or {}
    if (
        workspace.app_id
        and ("app_id" not in effective or effective["app_id"] is None)
        and not layered_config.filter_contains_key(raw_filters, "app_id")
    ):
        effective["app_id"] = workspace.app_id
    if (
        workspace.agent_id
        and ("agent_id" not in effective or effective["agent_id"] is None)
        and not layered_config.filter_contains_key(raw_filters, "agent_id")
    ):
        effective["agent_id"] = workspace.agent_id

    body: JSON = {
        "query": query,
        "filters": normalize_filters(raw_filters),
    }
    requested_top_k: int | None = None
    top_k = _first(effective, "top_k", "topK", "limit")
    if top_k is not None:
        requested_top_k = int(top_k)
        body["top_k"] = _search_fetch_limit(requested_top_k)
    elif workspace.recall.limit is not None:
        requested_top_k = workspace.recall.limit
        body["top_k"] = _search_fetch_limit(requested_top_k)
    if effective.get("threshold") is not None:
        body["threshold"] = effective["threshold"]
    for key in ("rerank", "explain", "latest_only", "current_only"):
        if key in effective:
            value = effective[key]
            if type(value) is not bool:
                raise TypeError(f"search_memories {key} must be a boolean")
            body[key] = value
    for key in ("event_from", "event_to"):
        if key in effective:
            value = effective[key]
            if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                raise ValueError(f"search_memories {key} must use YYYY-MM-DD")
            body[key] = value
    if body.get("event_from") and body.get("event_to") and (
        body["event_from"] > body["event_to"]
    ):
        raise ValueError("event_from must not be later than event_to")

    for key in ("user_id", "agent_id", "run_id", "app_id"):
        if effective.get(key):
            if isinstance(body["filters"], dict) and any(
                op in body["filters"] for op in ("AND", "OR", "NOT")
            ):
                body["filters"] = {"AND": [body["filters"], {key: effective[key]}]}
            else:
                body["filters"].setdefault(key, effective[key])

    if _uses_sidecar():
        if requested_top_k is not None:
            body["top_k"] = max(requested_top_k, min(body["top_k"], 200))
        app_id = _sidecar_search_app_id(effective, body["filters"])
        result = _sidecar_backend(
            "POST",
            "/v3/memories/search",
            {
                **body,
                "project_id": Config.sidecar_project_id,
                "app_id": app_id,
            },
        )
    else:
        if any(key in body for key in ("current_only", "event_from", "event_to")):
            raise ValueError("Current-fact and event controls require a sidecar-backed MCP bridge")
        result = _backend("POST", "/search", body)
    result = _without_expired(result)
    result = _limit_result_count(result, requested_top_k)
    return layered_config.apply_recall_to_search_result(result, workspace.recall)


def get_memories(args: JSON) -> JSON:
    include_expired = args.get("include_expired", False)
    if not isinstance(include_expired, bool):
        raise TypeError("get_memories include_expired must be a boolean")
    filters = args.get("filters") or {}
    values = _filter_values(filters)
    for key in ("user_id", "agent_id", "run_id", "app_id"):
        if args.get(key) is not None:
            values[key] = args[key]
    workspace = None if _SUPPRESS_WORKSPACE_DEFAULTS.get() else _active_workspace_config()
    if workspace is not None:
        if (
            workspace.app_id
            and ("app_id" not in args or args["app_id"] is None)
            and not layered_config.filter_contains_key(filters, "app_id")
            and "app_id" not in values
        ):
            values["app_id"] = workspace.app_id
        if (
            workspace.agent_id
            and ("agent_id" not in args or args["agent_id"] is None)
            and not layered_config.filter_contains_key(filters, "agent_id")
            and "agent_id" not in values
        ):
            values["agent_id"] = workspace.agent_id

    mode = args.get("mode")
    if mode is not None:
        if mode not in ("cursor", "count"):
            raise ValueError("get_memories mode must be cursor or count")
        if not _uses_sidecar():
            raise ValueError("Cursor listing requires a sidecar-backed MCP bridge")
        if mode == "count" and any(
            args.get(key) is not None for key in ("cursor", "page", "page_size")
        ):
            raise ValueError("Count mode does not accept cursor or page arguments")
        normalized = normalize_filters(filters)
        if not isinstance(normalized, dict) or any(
            key not in {"user_id", "agent_id", "run_id", "app_id", "type"}
            or not isinstance(value, str) or not value
            for key, value in normalized.items()
        ):
            raise ValueError("Unsupported cursor listing filter")
        values = normalized.copy()
        for key in ("user_id", "agent_id", "run_id", "app_id"):
            if args.get(key) is not None:
                if not isinstance(args[key], str) or not args[key]:
                    raise ValueError(f"get_memories {key} must be a non-empty string")
                values[key] = args[key]
        if workspace is not None:
            if (
                workspace.app_id
                and ("app_id" not in args or args["app_id"] is None)
                and "app_id" not in values
            ):
                values["app_id"] = workspace.app_id
            if (
                workspace.agent_id
                and ("agent_id" not in args or args["agent_id"] is None)
                and "agent_id" not in values
            ):
                values["agent_id"] = workspace.agent_id
        body = {
            "project_id": Config.sidecar_project_id,
            "mode": "page" if mode == "cursor" else "count",
            "filters": {key: value for key, value in values.items() if key != "app_id"},
            "include_expired": include_expired,
        }
        if mode == "cursor":
            body.update(cursor=args.get("cursor"), page_size=args.get("page_size", 20))
        requested_app_id = values.get("app_id")
        if isinstance(requested_app_id, str) and requested_app_id != "*":
            body["app_id"] = requested_app_id
        else:
            body["project_wide"] = True
        result = _sidecar_backend("POST", "/v1/memories/scan", body)
        if result.get("protocol") != "cursor-v1":
            raise ValueError("Cursor listing requires Sidecar 0.3.13+")
        return {
            **result, "count": len(result["results"]),
            "complete": not result["has_more"], "truncated": result["has_more"],
        }

    if _uses_sidecar():
        filters = []
        for field_name in ("user_id", "agent_id", "app_id", "run_id"):
            expected = values.get(field_name)
            if expected in (None, "*"):
                continue
            if isinstance(expected, dict) and isinstance(expected.get("in"), list):
                filters.append(
                    {
                        "field": field_name,
                        "operator": "in",
                        "value": expected["in"],
                    }
                )
            elif isinstance(expected, str):
                filters.append(
                    {
                        "field": field_name,
                        "operator": "equals",
                        "value": expected,
                    }
                )
        expected_type = values.get("type")
        if isinstance(expected_type, str) and expected_type != "*":
            filters.append(
                {
                    "field": "metadata",
                    "operator": "contains",
                    "value": {"key": "type", "value": expected_type},
                }
            )
        requested_app_id = values.get("app_id")
        body: JSON = {
            "project_id": Config.sidecar_project_id,
            "filters": filters,
            "page": int(args.get("page") or 1),
            "page_size": min(int(args.get("page_size") or 100), 100),
            "sort": "created_at_desc",
        }
        if isinstance(requested_app_id, str) and requested_app_id != "*":
            body["app_id"] = requested_app_id
        else:
            body["project_wide"] = True
        result = _sidecar_backend("POST", "/v1/memories/query", body)
        items = result.get("results") if isinstance(result, dict) else []
        if not isinstance(items, list):
            items = []
        visible = [
            memory
            for memory in items
            if (include_expired or not _is_expired(memory)) and _matches(memory, values)
        ]
        filtered_out = len(items) - len(visible)
        has_more = bool(result.get("has_more"))
        return {
            **result,
            "results": visible,
            "count": (
                len(visible) if filtered_out else int(result.get("total", len(visible)))
            ),
            "complete": not has_more and not filtered_out,
            "truncated": has_more or bool(filtered_out),
        }

    query = {k: values.get(k) for k in ("user_id", "agent_id", "run_id")}
    fetch_limit, requested_fetch_limit = _list_fetch_limit()
    if fetch_limit > 0:
        query["top_k"] = fetch_limit
    if include_expired:
        query["show_expired"] = True
    degraded_fetch_limit = False
    retry_limit = int(Config.backend_list_retry_limit)
    try:
        result = _backend("GET", "/memories", query=query)
    except BackendError as exc:
        if exc.status in {400, 422} and fetch_limit > retry_limit > 0:
            query["top_k"] = retry_limit
            fetch_limit = retry_limit
            degraded_fetch_limit = True
            result = _backend("GET", "/memories", query=query)
        else:
            raise
    items = result.get("results", result if isinstance(result, list) else [])
    if not isinstance(items, list):
        items = []
    filtered = [
        m
        for m in items
        if (include_expired or not _is_expired(m)) and _matches(m, values)
    ]
    backend_list_limit_verified = True
    if fetch_limit > 0 and 1 < len(items) < fetch_limit:
        backend_list_limit_verified = _backend_honors_list_limit(query)
    suspected_backend_cap = fetch_limit > retry_limit > 0 and len(items) == retry_limit
    truncated = fetch_limit > 0 and (
        len(items) >= fetch_limit
        or not backend_list_limit_verified
        or suspected_backend_cap
    )
    extra: JSON = {
        "fetch_limit": fetch_limit,
        "requested_fetch_limit": requested_fetch_limit,
        "backend_list_limit_verified": backend_list_limit_verified,
        "suspected_backend_cap": suspected_backend_cap,
        "truncated": truncated,
        "complete": not truncated,
    }
    warnings = []
    if degraded_fetch_limit:
        extra["degraded_fetch_limit"] = True
        warnings.append(
            f"Backend rejected requested list fetch limit {requested_fetch_limit}; "
            f"retried with {fetch_limit}."
        )
    if not backend_list_limit_verified:
        warnings.append(
            "Backend did not honor top_k=1; listing completeness cannot be verified."
        )
    if suspected_backend_cap:
        warnings.append(
            f"Backend returned {len(items)} rows, which matched configured legacy cap {retry_limit}; "
            "listing completeness cannot be verified."
        )
    if warnings:
        extra["warning"] = " ".join(warnings)
    return _paged(filtered, args, extra)


def get_memory(args: JSON) -> Any:
    memory_id = args.get("id") or args.get("memory_id")
    if not memory_id:
        raise ValueError("get_memory requires id")
    if _uses_sidecar():
        return _sidecar_backend(
            "GET",
            f"/v1/memories/{quote(str(memory_id), safe='')}",
            query={
                "project_id": Config.sidecar_project_id,
                "project_wide": True,
            },
        )
    return _backend("GET", f"/memories/{memory_id}")


def update_memory(args: JSON) -> Any:
    memory_id = args.get("id") or args.get("memory_id")
    text = args.get("text") or args.get("memory_content")
    if not memory_id or text is None:
        raise ValueError("update_memory requires id and text")
    if _uses_sidecar():
        patch = {"text": text}
        if "metadata" in args:
            patch["metadata"] = args["metadata"]
        return _sidecar_backend(
            "PATCH",
            f"/v1/memories/{quote(str(memory_id), safe='')}",
            patch,
            query={
                "project_id": Config.sidecar_project_id,
                "project_wide": True,
            },
        )
    return _backend(
        "PUT",
        f"/memories/{memory_id}",
        {"text": text, "metadata": args.get("metadata")},
    )


def delete_memory(args: JSON) -> Any:
    memory_id = args.get("id") or args.get("memory_id")
    if not memory_id:
        raise ValueError("delete_memory requires id")
    if _uses_sidecar():
        return _sidecar_backend(
            "DELETE",
            f"/v1/memories/{quote(str(memory_id), safe='')}",
            query={
                "project_id": Config.sidecar_project_id,
                "project_wide": True,
            },
        )
    return _backend("DELETE", f"/memories/{memory_id}")


def delete_all_memories(args: JSON) -> Any:
    scope = {
        key: args[key]
        for key in ("user_id", "agent_id", "run_id", "app_id")
        if args.get(key)
    }
    if not scope:
        raise ValueError(
            "delete_all_memories requires user_id, agent_id, run_id, or app_id"
        )

    if _uses_sidecar():
        if scope.get("app_id") and not any(
            scope.get(key) for key in ("user_id", "agent_id", "run_id")
        ):
            scope["user_id"] = Config.default_user_id

        deleted = []
        seen = set()
        while True:
            with _without_workspace_defaults():
                page = get_memories(
                    {
                        **scope,
                        "page": 1,
                        "page_size": 100,
                        "include_expired": True,
                    }
                )
            memories = page.get("results", [])
            memory_ids = [
                str(memory["id"])
                for memory in memories
                if isinstance(memory, dict) and memory.get("id")
            ]
            if not memory_ids:
                break
            repeated = [memory_id for memory_id in memory_ids if memory_id in seen]
            if repeated:
                raise BackendError(
                    409,
                    "Sidecar bulk delete made no progress; repeated memory IDs: "
                    + ", ".join(repeated[:5]),
                )
            for memory_id in memory_ids:
                delete_memory({"id": memory_id})
                seen.add(memory_id)
                deleted.append(memory_id)
        return {"message": f"Deleted {len(deleted)} memories", "deleted_ids": deleted}

    app_id = scope.get("app_id")
    if app_id:
        user_id = scope.get("user_id") or Config.default_user_id
        with _without_workspace_defaults():
            memories = get_memories(
                {
                    "user_id": user_id,
                    "app_id": app_id,
                    "page_size": 1000,
                    "include_expired": True,
                }
            )["results"]
        deleted = []
        for memory in memories:
            if memory.get("id"):
                delete_memory({"id": memory["id"]})
                deleted.append(memory["id"])
        return {"message": f"Deleted {len(deleted)} memories", "deleted_ids": deleted}

    query = {
        key: scope[key] for key in ("user_id", "agent_id", "run_id") if key in scope
    }
    return _backend("DELETE", "/memories", query=query)


def list_entities(args: JSON) -> Any:
    if _uses_sidecar():
        workspace = _active_workspace_config()
        app_id = args.get("app_id") or workspace.app_id or Config.default_app_id
        entities = []
        for entity_type in ("user", "agent", "run"):
            page = 1
            while True:
                result = _sidecar_backend(
                    "POST",
                    "/v1/entities/query",
                    {
                        "project_id": Config.sidecar_project_id,
                        "app_id": app_id,
                        "entity_type": entity_type,
                        "page": page,
                        "page_size": 100,
                    },
                )
                rows = result.get("results", []) if isinstance(result, dict) else []
                for row in rows:
                    if not isinstance(row, dict) or not row.get("entity_id"):
                        continue
                    entities.append(
                        {
                            "id": str(row["entity_id"]),
                            "type": entity_type,
                            "total_memories": int(row.get("memory_count") or 0),
                            "created_at": None,
                            "updated_at": row.get("updated_at")
                            or row.get("last_seen_at"),
                        }
                    )
                total = int(result.get("total") or 0) if isinstance(result, dict) else 0
                if not rows or page * 100 >= total:
                    break
                page += 1
        return sorted(entities, key=lambda entity: (entity["type"], entity["id"]))
    return _backend("GET", "/entities")


def delete_entities(args: JSON) -> Any:
    pairs = (
        ("user", args.get("user_id")),
        ("agent", args.get("agent_id")),
        ("run", args.get("run_id")),
    )
    if _uses_sidecar():
        app_id = args.get("app_id") or Config.default_app_id
        return {
            "results": [
                _sidecar_backend(
                    "DELETE",
                    (
                        f"/v1/entities/{quote(entity_type, safe='')}/"
                        f"{quote(str(entity_id), safe='')}"
                    ),
                    query={
                        "project_id": Config.sidecar_project_id,
                        "app_id": app_id,
                    },
                )
                for entity_type, entity_id in pairs
                if entity_id
            ]
        }
    if args.get("app_id"):
        raise ValueError(
            "delete_entities(app_id) is not supported by mem0 OSS server; use delete_all_memories with user_id and app_id"
        )
    deleted = []
    for entity_type, entity_id in pairs:
        if entity_id:
            deleted.append(_backend("DELETE", f"/entities/{entity_type}/{entity_id}"))
    return {"results": deleted}


def list_events(args: JSON) -> JSON:
    if _uses_sidecar():
        page = int(args.get("page") or 1)
        size = int(args.get("page_size") or args.get("pageSize") or 100)
        body: JSON = {
            "project_id": Config.sidecar_project_id,
            "page": page,
            "page_size": size,
        }
        if args.get("app_id"):
            body["app_id"] = args["app_id"]
        else:
            body["project_wide"] = True
        body["entity_filters"] = {
            key: args[key] for key in ("user_id", "agent_id", "run_id")
            if args.get(key)
        }
        for key in ("operation", "statuses"):
            if key in args:
                body[key] = args[key]
        principal = current_http_principal()
        if principal is not None and principal.mechanism != "disabled":
            if principal.credential_kind == "core_api_key" and not principal.credential_id:
                raise BackendError(403, "event listing requires a credential ID")
            body["channel"] = {
                "transport": "mcp",
                "credential_kind": principal.credential_kind,
                "credential_id": principal.credential_id,
            }
        result = _sidecar_backend("POST", "/v1/events/query", body)
        rows = result["results"]
        if any(not _can_read_event(event) for event in rows):
            raise BackendError(502, "Sidecar returned events outside the credential scope")
        return {
            "results": [_platform_event(event) for event in rows],
            "count": result["total"],
            "page": result["page"],
            "page_size": result["page_size"],
            "has_more": result["has_more"],
        }
    if any(key in args for key in ("app_id", "user_id", "agent_id", "run_id", "operation", "statuses")):
        raise ValueError("event filters require the durable sidecar backend")
    events = sorted(
        (event for event in EVENTS.values() if _can_read_event(event)),
        key=lambda event: event["created_at"], reverse=True,
    )
    return _paged(events, args)


def _platform_event(event: JSON) -> JSON:
    return {
        "event_id": event["id"],
        "status": event["status"],
        "memory_id": event.get("subject_id"),
        "results": event.get("result_previews", []),
        "result_count": event.get("result_count", 0),
        "created_at": event.get("requested_at"),
        "operation": event.get("operation"),
        "error": event.get("error", {}),
    }


def get_event_status(args: JSON) -> JSON:
    event_id = args.get("event_id")
    if not event_id:
        raise ValueError("get_event_status requires event_id")
    if isinstance(event_id, str) and event_id.startswith("dual:"):
        parts = event_id.split(":")
        if len(parts) != 3:
            raise ValueError("Invalid dual event ID")
        try:
            ids = [str(uuid.UUID(part)) for part in parts[1:]]
        except ValueError as exc:
            raise ValueError("Invalid dual event ID") from exc
        events = [get_event_status({"event_id": child}) for child in ids]
        statuses = {event["status"] for event in events}
        status = "SUCCEEDED" if statuses == {"SUCCEEDED"} else (
            "FAILED" if "FAILED" in statuses else "PENDING"
        )
        return {
            "event_id": event_id, "status": status, "events": events,
            "results": [row for event in events for row in event.get("results", [])],
            "result_count": sum(event.get("result_count", 0) for event in events),
        }
    if event_id not in EVENTS:
        if _uses_sidecar():
            event = _sidecar_backend(
                "GET",
                f"/v1/event/{quote(str(event_id), safe='')}",
                query={"project_id": Config.sidecar_project_id, "project_wide": True},
            )
            if not _can_read_event(event):
                raise BackendError(404, "event not found")
            return _platform_event({**event, "id": event_id})
        raise ValueError(f"event not found: {event_id}")
    event = EVENTS[event_id]
    if not _can_read_event(event):
        raise BackendError(404, "event not found")
    return event


TOOLS = {
    "add_memory": add_memory,
    "search_memories": search_memories,
    "get_memories": get_memories,
    "get_memory": get_memory,
    "update_memory": update_memory,
    "delete_memory": delete_memory,
    "delete_all_memories": delete_all_memories,
    "delete_entities": delete_entities,
    "list_entities": list_entities,
    "list_events": list_events,
    "get_event_status": get_event_status,
}


def tool_schema() -> list[JSON]:
    def schema(properties: JSON, required: list[str] | None = None) -> JSON:
        return {"type": "object", "properties": properties, "required": required or []}

    common = {
        "user_id": {"type": "string"},
        "agent_id": {"type": "string"},
        "run_id": {"type": "string"},
        "app_id": {"type": "string"},
        "filters": {"type": "object"},
        "metadata": {"type": "object"},
    }
    return [
        {
            "name": "add_memory",
            "description": "Save text or conversation history.",
            "inputSchema": schema(
                {
                    "text": {"type": "string"},
                    "messages": {"type": "array"},
                    "infer": {"type": "boolean"},
                    "extraction_mode": {"type": "string", "enum": ["single", "dual"]},
                    "custom_instructions": {"type": "string", "maxLength": 8192},
                    "agent_custom_instructions": {"type": "string", "maxLength": 8192},
                    "custom_categories": {"type": "array", "maxItems": 64},
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                    "expiration_date": {"type": "string"},
                    **common,
                }
            ),
        },
        {
            "name": "search_memories",
            "description": "Semantic search across memories.",
            "inputSchema": schema(
                {
                    "query": {"type": "string"},
                    "top_k": {"type": "integer"},
                    "threshold": {"type": "number"},
                    "rerank": {"type": "boolean"},
                    "latest_only": {"type": "boolean", "description": "Exclude memories explicitly marked superseded; does not infer fact recency."},
                    "explain": {"type": "boolean"},
                    "current_only": {"type": "boolean"},
                    "event_from": {"type": "string", "format": "date"},
                    "event_to": {"type": "string", "format": "date"},
                    **common,
                },
                ["query"],
            ),
        },
        {
            "name": "get_memories",
            "description": "List memories with filters and pagination.",
            "inputSchema": schema(
                {
                    "page": {"type": "integer"},
                    "page_size": {"type": "integer"},
                    "mode": {"type": "string", "enum": ["cursor", "count"]},
                    "cursor": {"type": "string"},
                    "include_expired": {"type": "boolean"},
                    **common,
                }
            ),
        },
        {
            "name": "get_memory",
            "description": "Retrieve one memory by ID.",
            "inputSchema": schema({"id": {"type": "string"}}, ["id"]),
        },
        {
            "name": "update_memory",
            "description": "Update memory text or metadata.",
            "inputSchema": schema(
                {
                    "id": {"type": "string"},
                    "text": {"type": "string"},
                    "metadata": {"type": "object"},
                },
                ["id"],
            ),
        },
        {
            "name": "delete_memory",
            "description": "Delete one memory by ID.",
            "inputSchema": schema({"id": {"type": "string"}}, ["id"]),
        },
        {
            "name": "delete_all_memories",
            "description": "Delete memories in a specific scope.",
            "inputSchema": schema(common),
        },
        {
            "name": "delete_entities",
            "description": "Delete user, agent, or run entities.",
            "inputSchema": schema(common),
        },
        {
            "name": "list_entities",
            "description": "List user, agent, and run entities.",
            "inputSchema": schema({"app_id": {"type": "string"}}),
        },
        {
            "name": "list_events",
            "description": "List durable Sidecar events visible to this credential, or process-local events with direct Core. Sidecar queries cover the latest 5000 events.",
            "inputSchema": schema(
                {
                    "page": {"type": "integer", "minimum": 1},
                    "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                    "app_id": {"type": "string"},
                    "user_id": {"type": "string"},
                    "agent_id": {"type": "string"},
                    "run_id": {"type": "string"},
                    "operation": {"type": "string", "enum": ["ADD", "SEARCH", "GET_ALL"]},
                    "statuses": {"type": "array", "items": {"type": "string"}},
                }
            ),
        },
        {
            "name": "get_event_status",
            "description": "Check an event status, including durable recovery with Sidecar.",
            "inputSchema": schema({"event_id": {"type": "string"}}, ["event_id"]),
        },
    ]


def _review_base():
    import re
    base=os.environ.get("MEM0_REVIEWED_FIXTURE_URL","")
    return base if re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]{1,5}",base) else None

_REVIEW_TOOLS={"submit_reviewed_memory":"submit","read_reviewed_receipt":"receipt"}

def _reviewed_call(msg_id, name, args, bound_key):
    import re
    if not (_review_base() and bound_key and type(args) is dict and set(args)=={"ref"} and isinstance(args["ref"],str) and re.fullmatch("[a-f0-9]{64}",args["ref"])):
        return _rpc_tool_error(msg_id,"Reviewed operation unavailable")
    try:
        import urllib.request
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),_NoRedirectHandler())
        req=Request(_review_base()+"/reviewed/"+_REVIEW_TOOLS[name],data=json.dumps(args).encode(),headers={"Content-Type":"application/json","X-API-Key":bound_key})
        with opener.open(req,timeout=8) as reply: result=json.load(reply)
        return {"jsonrpc":"2.0","id":msg_id,"result":{"content":[{"type":"text","text":json.dumps(result)}]}}
    except HTTPError as exc:
        with exc:
            if name == "submit_reviewed_memory" and exc.code == 409:
                try:
                    detail = json.loads(exc.read(1025))["detail"]
                except (ValueError, TypeError, KeyError, OSError, IncompleteRead):
                    detail = None
                expected = {"code": "growth_budget_exceeded", "retryable": False}
                if detail == expected and detail["retryable"] is False:
                    return _rpc_tool_error(msg_id, json.dumps(expected))
        return _rpc_tool_error(msg_id,"Reviewed operation unavailable")
    except Exception:
        return _rpc_tool_error(msg_id,"Reviewed operation unavailable")

def handle_rpc(message: JSON) -> JSON | None:
    msg_id = message.get("id")
    method = message.get("method")
    params = message.get("params", {})
    if not isinstance(method, str) or not isinstance(params, dict):
        return _rpc_error(msg_id, -32600, "invalid request")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mem0-oss-mcp", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tool_schema()}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in TOOLS:
            return _rpc_error(msg_id, -32602, f"unknown tool: {name}")
        try:
            result = TOOLS[name](args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, default=_json_default),
                        }
                    ]
                },
            }
        except BackendError as exc:
            return _rpc_tool_error(msg_id, f"backend error {exc.status}: {exc.body}")
        except Exception as exc:
            return _rpc_tool_error(msg_id, str(exc))
    if method and method.startswith("notifications/"):
        return None
    return _rpc_error(msg_id, -32601, f"method not found: {method}")


def _rpc_error(msg_id: Any, code: int, message: str) -> JSON:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _rpc_tool_error(msg_id: Any, message: str) -> JSON:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "result": {"isError": True, "content": [{"type": "text", "text": message}]},
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "mem0-oss-mcp"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(max(1.0, min(Config.timeout, 60.0)))

    def do_GET(self) -> None:
        if self.path == "/health":
            try:
                if _uses_sidecar():
                    _sidecar_backend("GET", "/readyz")
                else:
                    _backend("GET", "/configure")
                self._send_json({"status": "ok"})
            except Exception:
                self._send_json(
                    {"status": "error", "error": "backend unavailable"},
                    HTTPStatus.BAD_GATEWAY,
                )
            return
        self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if self.path == "/reviewed-mcp" and _review_base():
            import re
            values=self.headers.get_all("Authorization") or []
            if len(values)!=1 or not re.fullmatch(r"Bearer rvw1_[A-Za-z0-9_-]{43}",values[0]):
                self._send_json({"error":"unauthorized"},HTTPStatus.UNAUTHORIZED)
                return
            try:
                length=int(self.headers.get("Content-Length","0"))
                if not 0<length<=_MAX_MCP_REQUEST_BYTES:raise ValueError
                msg=json.loads(self.rfile.read(length))
                if not isinstance(msg,dict) or msg.get("jsonrpc")!="2.0":raise ValueError
                method=msg.get("method")
                versions=("2025-11-25","2025-06-18","2025-03-26")
                if method in ("initialize","notifications/initialized","tools/list"):
                    import urllib.request
                    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),_NoRedirectHandler())
                    req=Request(_review_base()+"/reviewed/discover",data=b"{}",headers={"Content-Type":"application/json","X-API-Key":values[0][7:]})
                    try:
                        with opener.open(req,timeout=5) as reply:
                            if json.load(reply)!={"active":True}:raise ValueError
                    except Exception:
                        self._send_json({"error":"discovery unavailable"},HTTPStatus.FORBIDDEN)
                        return
                    if method=="notifications/initialized" and "id" not in msg:
                        self.send_response(202);self.send_header("Content-Length","0");self.end_headers();return
                    if "id" not in msg:raise ValueError
                    if method=="initialize":
                        requested=msg.get("params",{}).get("protocolVersion")
                        result={"protocolVersion":requested if requested in versions else versions[0],"capabilities":{"tools":{}},"serverInfo":{"name":"reviewed","version":"1"}}
                    elif method=="tools/list":
                        result={"tools":[{"name":name,"description":"Use a previously approved reference","inputSchema":{"type":"object","properties":{"ref":{"type":"string","pattern":"^[a-f0-9]{64}$"}},"required":["ref"],"additionalProperties":False}} for name in _REVIEW_TOOLS]}
                    else:raise ValueError
                    self._send_json({"jsonrpc":"2.0","id":msg["id"],"result":result});return
                if method!="tools/call" or msg["params"]["name"] not in _REVIEW_TOOLS:raise ValueError
            except (ValueError,KeyError,TypeError):
                self._send_json({"error":"unsupported reviewed request"},HTTPStatus.BAD_REQUEST)
                return
            self._send_json(_reviewed_call(msg.get("id"),msg["params"]["name"],msg["params"].get("arguments"),values[0][7:]),HTTPStatus.OK)
            return
        if self.path.rstrip("/") != "/mcp":
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return
        authenticator = Config.authenticator
        if authenticator is None:
            self._send_json(
                {"error": "authentication unavailable"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        try:
            principal = authenticator.authenticate(
                self.headers.get("Authorization", "")
            )
        except Unauthorized:
            self._send_json(
                {"error": "unauthorized"},
                HTTPStatus.UNAUTHORIZED,
                headers={"WWW-Authenticate": "Bearer"},
            )
            return
        except AuthUnavailable:
            self._send_json(
                {"error": "authentication unavailable"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return

        with bind_http_principal(principal):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0:
                    raise ValueError
                if length > _MAX_MCP_REQUEST_BYTES:
                    self._send_json(
                        {"error": "request too large"},
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    )
                    return
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if isinstance(payload, list):
                    if not payload or len(payload) > _MAX_MCP_BATCH_ITEMS:
                        self._send_json(
                            _rpc_error(
                                None,
                                -32600,
                                "invalid request",
                            ),
                            HTTPStatus.BAD_REQUEST,
                        )
                        return
                    responses = [
                        response
                        for item in payload
                        if (
                            response := (
                                handle_rpc(item)
                                if isinstance(item, dict)
                                else _rpc_error(
                                    None,
                                    -32600,
                                    "invalid request",
                                )
                            )
                        )
                        is not None
                    ]
                    if responses:
                        self._send_json(responses)
                    else:
                        self.send_response(HTTPStatus.ACCEPTED)
                        self.end_headers()
                elif not isinstance(payload, dict):
                    self._send_json(
                        _rpc_error(None, -32600, "invalid request"),
                        HTTPStatus.BAD_REQUEST,
                    )
                else:
                    response = handle_rpc(payload)
                    if response is None:
                        self.send_response(HTTPStatus.ACCEPTED)
                        self.end_headers()
                    else:
                        self._send_json(response)
            except (ValueError, UnicodeDecodeError):
                self._send_json(
                    _rpc_error(None, -32700, "parse error"), HTTPStatus.BAD_REQUEST
                )

    def log_message(self, format: str, *args: Any) -> None:
        print(f"{self.address_string()} - {format % args}", file=sys.stderr)

    def _send_json(
        self,
        body: Any,
        status: HTTPStatus = HTTPStatus.OK,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        data = json.dumps(body, default=_json_default).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    try:
        Config.authenticator = McpAuthenticator.from_env(Config.base_url)
    except AuthConfigurationError as exc:
        raise SystemExit(str(exc)) from None
    if Config.sidecar_required and not _uses_sidecar():
        raise SystemExit("MEM0_SIDECAR_REQUIRED=true requires MEM0_SIDECAR_BASE_URL")
    if Config.sidecar_required and not Config.sidecar_api_key:
        raise SystemExit("MEM0_SIDECAR_REQUIRED=true requires MEM0_SIDECAR_API_KEY")
    _sidecar_healthy.clear()
    if Config.sidecar_required:
        try:
            _send_sidecar_heartbeat()
            _sidecar_healthy.set()
        except Exception:
            raise SystemExit(
                "required sidecar authentication or readiness check failed"
            ) from None
    httpd = ThreadingHTTPServer((Config.host, Config.port), Handler)
    heartbeat_stop = threading.Event()
    heartbeat_thread = None
    if _uses_sidecar():
        heartbeat_thread = threading.Thread(
            target=_heartbeat_loop,
            args=(heartbeat_stop,),
            name="mem0-sidecar-heartbeat",
            daemon=True,
        )
        heartbeat_thread.start()
    print(f"mem0-oss-mcp listening on {Config.host}:{Config.port}", file=sys.stderr)
    try:
        httpd.serve_forever()
    finally:
        heartbeat_stop.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=1.0)


if __name__ == "__main__":
    main()
