"""Workspace-layered configuration lookup, merging, write filtering, and recall shaping.

Priority order (highest to lowest):
1. Environment variables
2. Nearest ``.mem0.config.json`` walking upward from cwd (stopping at ``$HOME`` inclusive)
3. ``connection.json`` ``"workspaces"`` path-matching rules
4. ``connection.json`` ``"defaults"``
5. Built-in defaults

This module uses only the Python standard library and has no package-relative
imports so it can be imported either as ``mem0_oss_mcp.layered_config`` or as a
standalone module bundled into client release packages.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, MutableMapping, Sequence


CONFIG_FILENAME = ".mem0.config.json"
MANAGED_ENV_VAR = "_MEM0_OSS_MANAGED_ENV"

DEFAULT_AUTO_FLUSH = True
DEFAULT_MIN_QUERY_CHARS = 30
DEFAULT_IDLE_FLUSH_SECONDS = 900

_UNSET = object()
_CLEAR_RECALL = object()
_GLOB_CHARS = frozenset("*?[")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True, slots=True)
class RecallConfig:
    """Optional recall limit and L1/L0 response shaping settings."""

    limit: int | None = None
    l1_top_k: int | None = None
    l0_max_chars: int | None = None

    @property
    def is_configured(self) -> bool:
        return (
            self.limit is not None
            or self.l1_top_k is not None
            or self.l0_max_chars is not None
        )


@dataclass(frozen=True, slots=True)
class WorkspaceConfig:
    """Resolved 5-layer configuration for a workspace cwd."""

    app_id: str | None = None
    agent_id: str | None = None
    user_id: str | None = None
    auto_flush: bool = DEFAULT_AUTO_FLUSH
    min_query_chars: int = DEFAULT_MIN_QUERY_CHARS
    idle_flush_seconds: int = DEFAULT_IDLE_FLUSH_SECONDS
    write_filter_regex: tuple[str, ...] = ()
    recall: RecallConfig = RecallConfig()
    config_path: Path | None = None
    matched_workspace: str | None = None


def _warn(message: str) -> None:
    print(f"[mem0-oss] warning: {message}", file=sys.stderr)


def _is_clean_nonempty_str(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and re.search(r"[\x00-\x1f\x7f]", value) is None
    )


def _effective_home(home: str | Path | None, env: Mapping[str, str] | None) -> Path:
    if home is not None:
        return Path(home).expanduser().resolve(strict=False)
    if env is not None and env.get("HOME", "").strip():
        return Path(env["HOME"].strip()).expanduser().resolve(strict=False)
    return Path.home().resolve(strict=False)


def _expand_tilde(pattern: str, home_dir: Path) -> str:
    if pattern == "~":
        return str(home_dir)
    if pattern.startswith("~/"):
        return str(home_dir / pattern[2:])
    return pattern


def _resolve_path_with_prefix(path_str: str, home_dir: Path, *, resolve_prefix: bool) -> str:
    expanded = _expand_tilde(path_str.strip(), home_dir)
    if not expanded:
        return ""
    # Normalize redundant slashes while keeping POSIX leading slash semantics.
    path = Path(expanded).expanduser()
    if not resolve_prefix:
        return os.path.normpath(str(path))
    parts = path.parts
    if not parts:
        return ""
    static_parts: list[str] = []
    glob_parts: list[str] = []
    hit_glob = False
    for part in parts:
        if not hit_glob and not any(ch in _GLOB_CHARS for ch in part):
            static_parts.append(part)
        else:
            hit_glob = True
            glob_parts.append(part)
    if static_parts:
        prefix_path = Path(*static_parts)
        try:
            resolved_prefix = prefix_path.resolve(strict=False)
        except OSError:
            resolved_prefix = prefix_path
        if glob_parts:
            return os.path.normpath(str(resolved_prefix.joinpath(*glob_parts)))
        return os.path.normpath(str(resolved_prefix))
    return os.path.normpath(str(path))


def _path_parts(normalized: str) -> tuple[str, ...]:
    if not normalized:
        return ()
    return Path(normalized).parts


def _has_glob(parts: tuple[str, ...]) -> bool:
    return any(any(ch in _GLOB_CHARS for ch in part) for part in parts)


def _match_recursive(
    cwd_parts: tuple[str, ...],
    pat_parts: tuple[str, ...],
    *,
    prefix_allowed: bool,
) -> bool:
    """Match pattern segments supporting '**' wildcard segments."""
    memo: dict[tuple[int, int], bool] = {}

    def dp(i: int, j: int) -> bool:
        state = (i, j)
        if state in memo:
            return memo[state]
        if j == len(pat_parts):
            ans = True if prefix_allowed else i == len(cwd_parts)
        elif pat_parts[j] == "**":
            ans = dp(i, j + 1) or (i < len(cwd_parts) and dp(i + 1, j))
        elif i < len(cwd_parts) and fnmatch.fnmatchcase(cwd_parts[i], pat_parts[j]):
            ans = dp(i + 1, j + 1)
        else:
            ans = False
        memo[state] = ans
        return ans

    return dp(0, 0)


def _match_variant(
    cwd_parts: tuple[str, ...], pat_parts: tuple[str, ...]
) -> tuple[bool, bool, bool]:
    """Return (matched, is_exact_literal, is_exact_depth) for normalized parts."""
    if not pat_parts or not cwd_parts:
        return False, False, False
    is_literal = not _has_glob(pat_parts)
    if is_literal:
        if cwd_parts == pat_parts:
            return True, True, True
        if len(cwd_parts) > len(pat_parts) and cwd_parts[: len(pat_parts)] == pat_parts:
            return True, False, False
        return False, False, False

    if "**" in pat_parts:
        if _match_recursive(cwd_parts, pat_parts, prefix_allowed=False):
            return True, False, True
        if _match_recursive(cwd_parts, pat_parts, prefix_allowed=True):
            return True, False, False
        return False, False, False

    if len(cwd_parts) == len(pat_parts) and all(
        fnmatch.fnmatchcase(c, p) for c, p in zip(cwd_parts, pat_parts)
    ):
        return True, False, True
    if len(cwd_parts) > len(pat_parts) and all(
        fnmatch.fnmatchcase(c, p) for c, p in zip(cwd_parts[: len(pat_parts)], pat_parts)
    ):
        return True, False, False
    return False, False, False


def _literal_prefix_len(normalized_pattern: str) -> int:
    first_glob = len(normalized_pattern)
    for idx, ch in enumerate(normalized_pattern):
        if ch in _GLOB_CHARS:
            first_glob = idx
            break
    prefix = normalized_pattern[:first_glob]
    if first_glob < len(normalized_pattern) and len(prefix) > 1:
        prefix = prefix.rstrip("/")
    return len(prefix)


def _literal_char_count(normalized_pattern: str) -> int:
    return sum(1 for ch in normalized_pattern if ch not in {"*", "?", "[", "]"})


def _score_workspace_match(
    pattern: str, cwd_variants: tuple[tuple[str, ...], ...], home_dir: Path
) -> tuple[int, int, int, int, int, int, str] | None:
    best: tuple[int, int, int, int, int, int, str] | None = None
    for resolve_prefix in (True, False):
        norm_pat = _resolve_path_with_prefix(
            pattern, home_dir, resolve_prefix=resolve_prefix
        )
        pat_parts = _path_parts(norm_pat)
        if not pat_parts:
            continue
        is_literal = not _has_glob(pat_parts)
        prefix_len = _literal_prefix_len(norm_pat)
        literal_chars = _literal_char_count(norm_pat)
        for cwd_parts in cwd_variants:
            matched, is_exact_literal, is_exact_depth = _match_variant(
                cwd_parts, pat_parts
            )
            if not matched:
                continue
            score = (
                1 if is_exact_literal else 0,
                prefix_len,
                1 if is_literal else 0,
                1 if is_exact_depth else 0,
                literal_chars,
                len(pat_parts),
                norm_pat,
            )
            if best is None or score > best:
                best = score
    return best


def _extract_workspace_entries(
    workspaces: Any, source: str
) -> list[tuple[str, dict[str, Any]]]:
    entries: list[tuple[str, dict[str, Any]]] = []
    if workspaces is None:
        return entries
    if isinstance(workspaces, dict):
        for pattern, raw_cfg in workspaces.items():
            if not isinstance(pattern, str) or not pattern.strip():
                _warn(f"{source}: ignoring non-string workspace pattern")
                continue
            if not isinstance(raw_cfg, dict):
                _warn(f"{source}: workspace rule {pattern!r} must be a JSON object")
                continue
            entries.append((pattern, raw_cfg))
        return entries
    if isinstance(workspaces, list):
        for index, rule in enumerate(workspaces):
            if not isinstance(rule, dict):
                _warn(f"{source}: workspace rule #{index} must be a JSON object")
                continue
            pattern = (
                rule.get("path")
                if isinstance(rule.get("path"), str)
                else rule.get("pattern")
                if isinstance(rule.get("pattern"), str)
                else rule.get("match")
                if isinstance(rule.get("match"), str)
                else None
            )
            if not pattern or not pattern.strip():
                _warn(
                    f"{source}: workspace rule #{index} is missing a 'path'/'pattern' string"
                )
                continue
            nested = rule.get("config")
            cfg: dict[str, Any] = {
                k: v
                for k, v in rule.items()
                if k not in {"path", "pattern", "match", "config"}
            }
            if nested is not None:
                if not isinstance(nested, dict):
                    _warn(
                        f"{source}: workspace rule {pattern!r} 'config' must be a JSON object"
                    )
                    continue
                cfg = {**cfg, **nested}
            entries.append((pattern, cfg))
        return entries
    _warn(f"{source}: 'workspaces' must be an object or array")
    return entries


def match_workspace_rule(
    workspaces: Any,
    cwd: str | Path | None,
    home_dir: Path,
    *,
    source: str = "connection.json",
) -> tuple[str | None, dict[str, Any]]:
    """Choose the single most specific matching workspace rule deterministically."""
    entries = _extract_workspace_entries(workspaces, source)
    if not entries:
        return None, {}
    cwd_str = str(cwd) if cwd is not None else os.getcwd()
    raw_norm = _resolve_path_with_prefix(cwd_str, home_dir, resolve_prefix=False)
    res_norm = _resolve_path_with_prefix(cwd_str, home_dir, resolve_prefix=True)
    cwd_variants = tuple(
        parts
        for parts in dict.fromkeys((_path_parts(res_norm), _path_parts(raw_norm)))
        if parts
    )
    if not cwd_variants:
        return None, {}

    best_score: tuple[int, int, int, int, int, int, str] | None = None
    best_pattern: str | None = None
    best_config: dict[str, Any] = {}
    for pattern, cfg in entries:
        score = _score_workspace_match(pattern, cwd_variants, home_dir)
        if score is None:
            continue
        if best_score is None or score > best_score:
            best_score = score
            best_pattern = pattern
            best_config = cfg
    return best_pattern, best_config


def find_nearest_workspace_config(
    cwd: str | Path | None,
    *,
    home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Walk upward from cwd looking for ``.mem0.config.json``, stopping at ``$HOME`` inclusive."""
    home_dir = _effective_home(home, env)
    home_ancestors = set(home_dir.parents)
    raw_cwd = str(cwd) if cwd is not None else os.getcwd()
    start = Path(raw_cwd or os.getcwd()).expanduser().resolve(strict=False)
    current = start
    while current not in home_ancestors:
        candidate = current / CONFIG_FILENAME
        try:
            is_file = candidate.is_file()
        except OSError as exc:
            _warn(f"cannot inspect {candidate}: {exc}")
            is_file = False
        if is_file:
            return candidate
        if current == home_dir or current.parent == current:
            break
        current = current.parent
    return None


def _read_json_dict(path: Path, *, label: str) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _warn(f"failed to read {label} at {path}: {exc}")
        return {}
    if not isinstance(parsed, dict):
        _warn(f"{label} at {path} must contain a JSON object")
        return {}
    return parsed


def _normalize_recall_layer(raw: Any, source: str) -> dict[str, Any] | object:
    if raw is None:
        return _CLEAR_RECALL
    if not isinstance(raw, dict):
        _warn(f"{source}: 'recall' must be an object; ignoring")
        return _UNSET
    cleaned: dict[str, Any] = {}
    for key, minimum in (("limit", 1), ("l1_top_k", 0), ("l0_max_chars", 1)):
        if key not in raw:
            continue
        value = raw[key]
        if value is None:
            cleaned[key] = None
        elif isinstance(value, int) and not isinstance(value, bool) and value >= minimum:
            cleaned[key] = value
        else:
            _warn(f"{source}: recall.{key} must be an integer >= {minimum}; ignoring")
    return cleaned


def _normalize_layer(raw: Any, source: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        _warn(f"{source}: expected a JSON object; ignoring")
        return {}
    layer: dict[str, Any] = {}

    for key in ("app_id", "agent_id", "user_id"):
        if key not in raw:
            continue
        value = raw[key]
        if value is None:
            layer[key] = None
        elif _is_clean_nonempty_str(value):
            layer[key] = value.strip()
        else:
            _warn(f"{source}: {key} must be a non-empty string; ignoring")

    if "auto_flush" in raw:
        value = raw["auto_flush"]
        if isinstance(value, bool):
            layer["auto_flush"] = value
        else:
            _warn(f"{source}: auto_flush must be a boolean; ignoring")

    for key, minimum in (("min_query_chars", 1), ("idle_flush_seconds", 0)):
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, int) and not isinstance(value, bool) and value >= minimum:
            layer[key] = value
        else:
            _warn(f"{source}: {key} must be an integer >= {minimum}; ignoring")

    if "write_filter_regex" in raw:
        value = raw["write_filter_regex"]
        if value is None:
            layer["write_filter_regex"] = ()
        elif isinstance(value, str):
            layer["write_filter_regex"] = (value,) if value else ()
        elif isinstance(value, list):
            items: list[str] = []
            for idx, entry in enumerate(value):
                if isinstance(entry, str):
                    if entry:
                        items.append(entry)
                else:
                    _warn(
                        f"{source}: write_filter_regex[{idx}] must be a string; skipping entry"
                    )
            layer["write_filter_regex"] = tuple(items)
        else:
            _warn(
                f"{source}: write_filter_regex must be a string or list of strings; ignoring"
            )

    if "recall" in raw:
        recall_layer = _normalize_recall_layer(raw["recall"], source)
        if recall_layer is not _UNSET:
            layer["recall"] = recall_layer

    return layer


def _parse_bool_env(raw: str, name: str) -> bool | object:
    normalized = raw.strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    _warn(f"env {name}: invalid boolean {raw!r}; ignoring")
    return _UNSET


def _parse_int_env(raw: str, name: str, minimum: int) -> int | object:
    try:
        parsed = int(raw.strip())
    except ValueError:
        _warn(f"env {name}: invalid integer {raw!r}; ignoring")
        return _UNSET
    if parsed < minimum:
        _warn(f"env {name}: must be >= {minimum}; ignoring")
        return _UNSET
    return parsed


def _parse_env_layer(env: Mapping[str, str]) -> dict[str, Any]:
    layer: dict[str, Any] = {}

    def first_nonempty(*names: str) -> str | None:
        for name in names:
            raw = env.get(name)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    app_id = first_nonempty("MEM0_APP_ID", "MEM0_PROJECT_ID")
    if app_id is not None:
        layer["app_id"] = app_id

    agent_id = first_nonempty("MEM0_AGENT_ID")
    if agent_id is not None:
        layer["agent_id"] = agent_id

    user_id = first_nonempty("MEM0_CODE_USER_ID", "MEM0_USER_ID")
    if user_id is not None:
        layer["user_id"] = user_id

    auto_flush_raw = first_nonempty("MEM0_CODE_AUTO_FLUSH")
    if auto_flush_raw is not None:
        parsed_bool = _parse_bool_env(auto_flush_raw, "MEM0_CODE_AUTO_FLUSH")
        if parsed_bool is not _UNSET:
            layer["auto_flush"] = parsed_bool

    min_query_raw = first_nonempty("MEM0_CODE_MIN_QUERY_CHARS")
    if min_query_raw is not None:
        parsed_int = _parse_int_env(min_query_raw, "MEM0_CODE_MIN_QUERY_CHARS", 1)
        if parsed_int is not _UNSET:
            layer["min_query_chars"] = parsed_int

    idle_raw = first_nonempty("MEM0_CODE_IDLE_FLUSH_SECONDS")
    if idle_raw is not None:
        parsed_int = _parse_int_env(idle_raw, "MEM0_CODE_IDLE_FLUSH_SECONDS", 0)
        if parsed_int is not _UNSET:
            layer["idle_flush_seconds"] = parsed_int

    regex_raw = env.get("MEM0_WRITE_FILTER_REGEX")
    if isinstance(regex_raw, str) and regex_raw.strip():
        stripped = regex_raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            try:
                parsed_list = json.loads(stripped)
            except json.JSONDecodeError:
                parsed_list = None
            if isinstance(parsed_list, list) and all(
                isinstance(entry, str) for entry in parsed_list
            ):
                layer["write_filter_regex"] = tuple(
                    entry for entry in parsed_list if entry
                )
            else:
                layer["write_filter_regex"] = (stripped,)
        else:
            layer["write_filter_regex"] = (stripped,)

    recall: dict[str, Any] = {}
    for env_name, key, minimum in (
        ("MEM0_RECALL_LIMIT", "limit", 1),
        ("MEM0_RECALL_L1_TOP_K", "l1_top_k", 0),
        ("MEM0_RECALL_L0_MAX_CHARS", "l0_max_chars", 1),
    ):
        raw = first_nonempty(env_name)
        if raw is not None:
            parsed_int = _parse_int_env(raw, env_name, minimum)
            if parsed_int is not _UNSET:
                recall[key] = parsed_int
    if recall:
        layer["recall"] = recall

    return layer


def _merge_layers(*layers: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {
        "app_id": None,
        "agent_id": None,
        "user_id": None,
        "auto_flush": DEFAULT_AUTO_FLUSH,
        "min_query_chars": DEFAULT_MIN_QUERY_CHARS,
        "idle_flush_seconds": DEFAULT_IDLE_FLUSH_SECONDS,
        "write_filter_regex": (),
        "recall": {},
    }
    for layer in layers:
        if not layer:
            continue
        for key, value in layer.items():
            if key == "recall":
                if value is _CLEAR_RECALL:
                    merged["recall"] = {}
                elif isinstance(value, dict):
                    merged["recall"] = {**merged["recall"], **value}
            else:
                merged[key] = value
    return merged


def _read_managed_env(environ: Mapping[str, str]) -> dict[str, str]:
    raw = environ.get(MANAGED_ENV_VAR, "")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        k: v for k, v in parsed.items() if isinstance(k, str) and isinstance(v, str)
    }


def extract_user_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Return environment excluding entries synthesized by mem0-oss bootstrap."""
    managed = _read_managed_env(environ)
    if not managed:
        return dict(environ)
    return {
        k: v
        for k, v in environ.items()
        if k != MANAGED_ENV_VAR and not (k in managed and v == managed[k])
    }


def apply_config_to_env(
    config: WorkspaceConfig,
    environ: MutableMapping[str, str],
    *,
    include_hook_env: bool = True,
) -> None:
    """Apply resolved config to ``environ`` without shadowing explicit user env vars."""
    previous_managed = _read_managed_env(environ)
    for key, previous_value in previous_managed.items():
        if environ.get(key) == previous_value:
            environ.pop(key, None)
    environ.pop(MANAGED_ENV_VAR, None)

    desired: dict[str, str] = {}
    if include_hook_env:
        desired["MEM0_CODE_AUTO_FLUSH"] = "true" if config.auto_flush else "false"
        desired["MEM0_CODE_MIN_QUERY_CHARS"] = str(config.min_query_chars)
        desired["MEM0_CODE_IDLE_FLUSH_SECONDS"] = str(config.idle_flush_seconds)
    if config.app_id is not None:
        desired["MEM0_APP_ID"] = config.app_id
        if include_hook_env:
            desired["MEM0_PROJECT_ID"] = config.app_id
    if config.agent_id is not None:
        desired["MEM0_AGENT_ID"] = config.agent_id
    if config.user_id is not None:
        desired["MEM0_USER_ID"] = config.user_id

    written: dict[str, str] = {}
    for key, value in desired.items():
        existing = environ.get(key)
        if isinstance(existing, str) and existing.strip():
            continue
        environ[key] = value
        written[key] = value

    if written:
        environ[MANAGED_ENV_VAR] = json.dumps(written, separators=(",", ":"))


def resolve_workspace_config(
    cwd: str | Path | None = None,
    *,
    connection_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    home: str | Path | None = None,
) -> WorkspaceConfig:
    """Resolve the 5-layer workspace configuration for ``cwd``."""
    raw_env = os.environ if env is None else env
    user_env = extract_user_env(raw_env)
    home_dir = _effective_home(home, user_env)

    connection_top_layer: dict[str, Any] = {}
    connection_defaults_layer: dict[str, Any] = {}
    connection_workspace_layer: dict[str, Any] = {}
    matched_workspace: str | None = None

    if connection_path is not None:
        conn_path = Path(connection_path).expanduser()
        if conn_path.is_file():
            conn_data = _read_json_dict(conn_path, label="connection.json")
            top_subset = {
                k: conn_data[k]
                for k in ("user_id", "app_id", "agent_id")
                if k in conn_data
            }
            if top_subset:
                connection_top_layer = _normalize_layer(top_subset, "connection.json")
            if "defaults" in conn_data:
                connection_defaults_layer = _normalize_layer(
                    conn_data["defaults"], "connection.json defaults"
                )
            if "workspaces" in conn_data:
                matched_workspace, matched_raw = match_workspace_rule(
                    conn_data["workspaces"], cwd, home_dir
                )
                if matched_workspace is not None:
                    connection_workspace_layer = _normalize_layer(
                        matched_raw, f"connection.json workspace {matched_workspace!r}"
                    )

    workspace_config_path = find_nearest_workspace_config(cwd, home=home_dir, env=user_env)
    workspace_file_layer: dict[str, Any] = {}
    if workspace_config_path is not None:
        raw_workspace = _read_json_dict(workspace_config_path, label=CONFIG_FILENAME)
        workspace_file_layer = _normalize_layer(
            raw_workspace, str(workspace_config_path)
        )

    env_layer = _parse_env_layer(user_env)
    merged = _merge_layers(
        connection_top_layer,
        connection_defaults_layer,
        connection_workspace_layer,
        workspace_file_layer,
        env_layer,
    )
    recall_raw = merged["recall"]
    recall = RecallConfig(
        limit=recall_raw.get("limit"),
        l1_top_k=recall_raw.get("l1_top_k"),
        l0_max_chars=recall_raw.get("l0_max_chars"),
    )
    return WorkspaceConfig(
        app_id=merged["app_id"],
        agent_id=merged["agent_id"],
        user_id=merged["user_id"],
        auto_flush=merged["auto_flush"],
        min_query_chars=merged["min_query_chars"],
        idle_flush_seconds=merged["idle_flush_seconds"],
        write_filter_regex=merged["write_filter_regex"],
        recall=recall,
        config_path=workspace_config_path,
        matched_workspace=matched_workspace,
    )


def compile_write_filters(patterns: Iterable[str]) -> list[re.Pattern[str]]:
    """Compile pre-write regexes, failing open with warnings on invalid entries."""
    compiled: list[re.Pattern[str]] = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern:
            continue
        try:
            compiled.append(re.compile(pattern))
        except re.error as exc:
            _warn(f"invalid write_filter_regex {pattern!r}: {exc}; skipping")
    return compiled


def matches_write_filter(text: str, compiled: Sequence[re.Pattern[str]]) -> bool:
    return any(pattern.search(text) is not None for pattern in compiled)


def _filter_messages_compiled(
    messages: list[Any], compiled: Sequence[re.Pattern[str]]
) -> tuple[list[Any], int]:
    kept: list[Any] = []
    dropped = 0
    for message in messages:
        text = (
            message.get("content")
            if isinstance(message, dict)
            else message
            if isinstance(message, str)
            else ""
        )
        if isinstance(text, str) and matches_write_filter(text, compiled):
            dropped += 1
        else:
            kept.append(message)
    return kept, dropped


def filter_write_messages(
    messages: list[Any], patterns: Iterable[str]
) -> tuple[list[Any], int]:
    """Drop messages matching ``write_filter_regex``; returns ``(kept, dropped_count)``."""
    compiled = compile_write_filters(patterns)
    if not compiled:
        return list(messages), 0
    return _filter_messages_compiled(messages, compiled)


def filter_add_memory_args(
    args: dict[str, Any], patterns: Iterable[str]
) -> tuple[dict[str, Any] | None, int]:
    """Filter MCP ``add_memory`` inputs; returns ``(None, count)`` when whole batch is dropped."""
    compiled = compile_write_filters(patterns)
    if not compiled:
        return args, 0
    messages = args.get("messages")
    if isinstance(messages, list) and messages:
        kept, dropped = _filter_messages_compiled(messages, compiled)
        if not kept:
            return None, dropped
        if dropped:
            return {**args, "messages": kept}, dropped
        return args, 0
    text = args.get("text") or args.get("content")
    if isinstance(text, str) and matches_write_filter(text, compiled):
        return None, 1
    return args, 0


def truncate_l0_text(text: str, max_chars: int) -> str:
    """Truncate text to ``max_chars`` characters (including ellipsis) for L0 summaries."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    prefix = text[: max_chars - 1].rstrip()
    return (prefix if prefix else text[: max_chars - 1]) + "…"


def shape_recall_memories(
    memories: list[Any], recall: RecallConfig
) -> list[Any]:
    """Keep top ``l1_top_k`` full (L1) and truncate the rest to ``l0_max_chars`` (L0)."""
    if recall.l0_max_chars is None:
        return memories
    l1_top_k = recall.l1_top_k if recall.l1_top_k is not None else 0
    shaped: list[Any] = []
    for index, item in enumerate(memories):
        if index < l1_top_k or not isinstance(item, dict):
            shaped.append(item)
            continue
        updated = dict(item)
        if isinstance(updated.get("memory"), str):
            updated["memory"] = truncate_l0_text(updated["memory"], recall.l0_max_chars)
        if isinstance(updated.get("text"), str):
            updated["text"] = truncate_l0_text(updated["text"], recall.l0_max_chars)
        shaped.append(updated)
    return shaped


def apply_recall_to_search_result(
    result: Any,
    recall: RecallConfig,
    *,
    effective_limit: int | None = None,
) -> Any:
    """Apply optional count limit and L1/L0 recall shaping to a search response."""
    if not recall.is_configured and effective_limit is None:
        return result
    if isinstance(result, list):
        items = result[:effective_limit] if effective_limit is not None else list(result)
        return shape_recall_memories(items, recall)
    if isinstance(result, dict) and isinstance(result.get("results"), list):
        items = (
            result["results"][:effective_limit]
            if effective_limit is not None
            else list(result["results"])
        )
        shaped = shape_recall_memories(items, recall)
        out = dict(result)
        out["results"] = shaped
        if "count" in out:
            out["count"] = len(shaped)
        return out
    return result


def filter_contains_key(filters: Any, target_key: str) -> bool:
    """Return True if ``target_key`` already appears in a Mem0 filter expression."""
    if isinstance(filters, list):
        return any(filter_contains_key(item, target_key) for item in filters)
    if not isinstance(filters, dict):
        return False
    for key, value in filters.items():
        if key == target_key:
            return True
        if key in {"AND", "OR", "NOT", "metadata"} and filter_contains_key(
            value, target_key
        ):
            return True
    return False
