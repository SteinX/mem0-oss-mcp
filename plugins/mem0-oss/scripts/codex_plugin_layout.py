from __future__ import annotations

import shlex
import shutil
import json
from dataclasses import dataclass
from pathlib import Path

from release_config import strip_codex_hook_env_defaults


@dataclass(frozen=True, slots=True)
class PluginLayoutError(ValueError):
    path: Path

    def __str__(self) -> str:
        return f"not a Mem0 plugin directory: {self.path}"


def upstream_plugin_directory(path: Path) -> Path:
    root = path.expanduser().resolve()
    for candidate in (root, root / "integrations/codex-plugin", root / "integrations/mem0-plugin"):
        if (candidate / ".codex-plugin/plugin.json").is_file():
            return candidate
    raise PluginLayoutError(root)


def hook_template_path(plugin_root: Path) -> Path:
    native = plugin_root / "hooks/hooks.json"
    return native if (plugin_root / "core").is_dir() and native.is_file() else plugin_root / "hooks/codex-hooks.json"


def _replace_once(content: str, anchor: str, replacement: str, label: str) -> str:
    if content.count(anchor) != 1:
        raise ValueError(f"native Mem0 {label} contract changed; cannot safely adapt")
    return content.replace(anchor, replacement, 1)


def _layered_config_source() -> Path:
    return Path(__file__).resolve().parents[3] / "src/mem0_oss_mcp/layered_config.py"


def _patch_memory_core(runtime: Path) -> None:
    content = runtime.read_text(encoding="utf-8")
    anchor = "from __future__ import annotations\n"
    add_anchor = '{**body, "messages": messages},\n                15,'
    count_anchor = 'def _result_count(response: dict[str, Any] | list[Any]) -> int:\n    if isinstance(response, dict):'
    content = _replace_once(content, anchor, anchor + "\nimport mem0_oss_bootstrap\n", "import")
    content = _replace_once(
        content,
        add_anchor,
        '{**body, "messages": messages, **mem0_oss_bootstrap.batch_options(packet_id, index)},\n                90,',
        "flush",
    )
    content = _replace_once(
        content,
        count_anchor,
        count_anchor
        + '\n        count = response.get("result_count")'
        + '\n        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:'
        + '\n            return count',
        "event",
    )

    if "def _search_filters(" in content:
        search_filters_old = (
            'def _search_filters(user: str, repo: RepoContext, scope: str) -> dict[str, Any]:\n'
            '    """Build the scope filter: app_id scopes to the repo, then union shared and personal lanes."""\n'
            '    app_scope = {"app_id": repo.app_id}\n'
            '    mine = {"AND": [{"user_id": user}, app_scope]}\n'
            '    if scope == "mine":\n'
            '        return mine\n'
            '    projects = [{"AND": [{"agent_id": project_id}, app_scope]} for project_id in _shared_project_ids(repo)]\n'
            '    shared: dict[str, Any] = projects[0] if len(projects) == 1 else {"OR": projects}\n'
            '    if scope == "dir" and repo.directory:\n'
            '        shared = {"AND": [shared, {"metadata": {"dirs": {"contains": repo.directory}}}]}\n'
            '    return {"OR": [shared, mine]}'
        )
        search_filters_new = (
            'def _search_filters(user: str, repo: RepoContext, scope: str) -> dict[str, Any]:\n'
            '    """Build the scope filter: app_id scopes to the repo, then union shared and personal lanes."""\n'
            '    configured_agent = _scope_value(mem0_oss_bootstrap.configured_agent_id(repo.cwd))\n'
            '    app_scope = {"app_id": repo.app_id}\n'
            '    mine = {"AND": [{"user_id": user}, app_scope, *([{"agent_id": configured_agent}] if configured_agent else [])]}\n'
            '    if scope == "mine":\n'
            '        return mine\n'
            '    project_ids = [configured_agent] if configured_agent else _shared_project_ids(repo)\n'
            '    projects = [{"AND": [{"agent_id": project_id}, app_scope]} for project_id in project_ids]\n'
            '    shared: dict[str, Any] = projects[0] if len(projects) == 1 else {"OR": projects}\n'
            '    if scope == "dir" and repo.directory:\n'
            '        shared = {"AND": [shared, {"metadata": {"dirs": {"contains": repo.directory}}}]}\n'
            '    return {"OR": [shared, mine]}'
        )
        content = _replace_once(content, search_filters_old, search_filters_new, "search filters")

    if "def _legacy_project_id(" in content:
        legacy_old = (
            'def _legacy_project_id(cwd: str, root: str, raw_remote: str, identity: str) -> str:\n'
            '    """Use the repository namespace created by the previous Mem0 plugin."""\n'
            '    configured = _scope_value(os.environ.get("MEM0_PROJECT_ID"))'
        )
        legacy_new = (
            'def _legacy_project_id(cwd: str, root: str, raw_remote: str, identity: str) -> str:\n'
            '    """Use the repository namespace created by the previous Mem0 plugin."""\n'
            '    configured = _scope_value(mem0_oss_bootstrap.configured_app_id(cwd) or os.environ.get("MEM0_PROJECT_ID"))'
        )
        content = _replace_once(content, legacy_old, legacy_new, "app_id scope")

    if "def flush_session(" in content:
        content = _replace_once(
            content,
            "    write_project = _scope_value(repo.project_id)",
            '    write_project = _scope_value(mem0_oss_bootstrap.configured_agent_id(hook_input.get("cwd") or repo.cwd) or repo.project_id)',
            "flush agent_id",
        )
        content = _replace_once(
            content,
            "            for batch in extraction_message_batches(\n                build_extraction_messages(structured)\n            )",
            '            for batch in extraction_message_batches(\n                mem0_oss_bootstrap.filter_write_messages(\n                    build_extraction_messages(structured),\n                    cwd=hook_input.get("cwd") or repo.cwd,\n                )\n            )',
            "flush write filter",
        )

    if "def search_memories(" in content:
        content = _replace_once(
            content,
            '            else _int_option("top_k", "MEM0_CODE_TOP_K", 3),',
            '            else mem0_oss_bootstrap.recall_limit(_int_option("top_k", "MEM0_CODE_TOP_K", 3), cwd=repo.cwd),',
            "search recall limit",
        )
        search_shape_old = (
            "        if track_session:\n"
            "            returned_memories = store.unseen(session_id, repo.identity, memories)\n"
            "            store.mark_injected(session_id, repo.identity, returned_memories)\n"
            "            already_shown_count = len(memories) - len(returned_memories)\n"
            "        else:\n"
            "            returned_memories = memories\n"
            "            already_shown_count = 0"
        )
        search_shape_new = (
            "        if track_session:\n"
            "            returned_memories = mem0_oss_bootstrap.shape_recall_memories(\n"
            "                store.unseen(session_id, repo.identity, memories), cwd=repo.cwd\n"
            "            )\n"
            "            store.mark_injected(session_id, repo.identity, returned_memories)\n"
            "            already_shown_count = len(memories) - len(returned_memories)\n"
            "        else:\n"
            "            returned_memories = mem0_oss_bootstrap.shape_recall_memories(memories, cwd=repo.cwd)\n"
            "            already_shown_count = 0"
        )
        content = _replace_once(content, search_shape_old, search_shape_new, "search recall shaping")

    runtime.write_text(content, encoding="utf-8")


def _patch_hook_runner(hook_runner: Path) -> None:
    content = hook_runner.read_text(encoding="utf-8")
    anchor = "from __future__ import annotations\n"
    content = _replace_once(content, anchor, anchor + "\nimport mem0_oss_bootstrap\n", "hook_runner import")
    content = _replace_once(
        content,
        "    repo, session_id, prompt, _ = record_user_prompt(store, hook_input)",
        '    mem0_oss_bootstrap.apply_workspace_config(hook_input.get("cwd"))\n'
        "    repo, session_id, prompt, _ = record_user_prompt(store, hook_input)",
        "hook_runner first prompt cwd",
    )
    content = _replace_once(
        content,
        '        top_k=5, operation="first-prompt-search", timeout=2,',
        '        top_k=mem0_oss_bootstrap.recall_limit(5, cwd=hook_input.get("cwd") or repo.cwd), operation="first-prompt-search", timeout=2,',
        "hook_runner first prompt top_k",
    )
    content = _replace_once(
        content,
        "    hook_input = read_hook_input()\n",
        '    hook_input = read_hook_input()\n    mem0_oss_bootstrap.apply_workspace_config(hook_input.get("cwd"))\n',
        "hook_runner run cwd",
    )
    hook_runner.write_text(content, encoding="utf-8")


def _patch_flush_worker(worker: Path) -> None:
    content = worker.read_text(encoding="utf-8")
    anchor = "from __future__ import annotations\n"
    content = _replace_once(content, anchor, anchor + "\nimport mem0_oss_bootstrap\n", "flush_worker import")
    content = _replace_once(
        content,
        '        wait_for_inflight = bool(payload.get("wait_for_inflight"))\n',
        '        wait_for_inflight = bool(payload.get("wait_for_inflight"))\n'
        '        mem0_oss_bootstrap.apply_workspace_config(hook_input.get("cwd"))\n'
        '        if mem0_oss_bootstrap.should_skip_flush_worker(reason, hook_input.get("cwd")):\n'
        "            completed = True\n"
        "            return 0\n",
        "flush_worker auto_flush",
    )
    worker.write_text(content, encoding="utf-8")


def write_native_oss_adapter(adapter_root: Path, plugin_root: Path) -> None:
    core = plugin_root / "core"
    if core.is_dir():
        shutil.copy2(_layered_config_source(), core / "layered_config.py")
        shutil.copy2(adapter_root / "sitecustomize.py", core / "mem0_oss_adapter.py")
        shutil.copy2(adapter_root / "mem0_oss_native_sitecustomize.py", core / "mem0_oss_bootstrap.py")
        (core / "sitecustomize.py").write_text("import mem0_oss_bootstrap\n", encoding="utf-8")
        runtime = core / "memory_core.py"
        if runtime.is_file():
            _patch_memory_core(runtime)
        hook_runner = core / "hook_runner.py"
        if hook_runner.is_file():
            _patch_hook_runner(hook_runner)
        flush_worker = core / "flush_worker.py"
        if flush_worker.is_file():
            _patch_flush_worker(flush_worker)
        for name in ("search", "remember"):
            target = plugin_root / "skills" / name / "SKILL.md"
            if target.is_file():
                shutil.copy2(adapter_root / name / "SKILL.md", target)
        apply_native_hook_defaults(plugin_root)


def apply_hook_env_defaults(config: dict) -> dict:
    """Strip legacy Codex hook shell defaults so layered config is never shadowed."""
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return config
    for _event, entries in hooks.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for hook in entry.get("hooks", []):
                if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                    hook["command"] = strip_codex_hook_env_defaults(hook["command"])
    return config


def apply_native_hook_defaults(plugin_root: Path) -> None:
    """Persist tuned Codex hook env defaults in a native plugin's hooks.json."""
    hooks_path = plugin_root / "hooks" / "hooks.json"
    if not ((plugin_root / "core").is_dir() and hooks_path.is_file()):
        return
    config = json.loads(hooks_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        return
    apply_hook_env_defaults(config)
    hooks_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def bind_native_data_directory(plugin_root: Path, data_dir: Path) -> None:
    if not (plugin_root / "core").is_dir():
        return
    (plugin_root / ".mem0-oss-runtime.json").write_text(
        json.dumps({"data_dir": str(data_dir)}) + "\n", encoding="utf-8"
    )
    for name in (".mcp.json", ".codex-mcp.json"):
        path = plugin_root / name
        config = json.loads(path.read_text(encoding="utf-8"))
        for server in config["mcpServers"].values():
            if server.get("command"):
                server.setdefault("env", {})["MEM0_CODE_DATA_DIR"] = str(data_dir)
        path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def native_hook_variables(plugin_root: Path, data_dir: Path) -> list[str]:
    return [
        f"export PLUGIN_ROOT={shlex.quote(str(plugin_root))}",
        f"export PLUGIN_DATA={shlex.quote(str(data_dir))}",
        f"export PYTHONPATH={shlex.quote(str(plugin_root / 'core'))}:${{PYTHONPATH:-}}",
    ]
