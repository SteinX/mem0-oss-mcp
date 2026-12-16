# Mem0 OSS Codex Plugin

This plugin connects Codex to a self-hosted `mem0-oss-mcp` bridge.

The repository copy is environment-driven. It starts the bundled stdio bridge
and expects the Codex process to provide the bridge URL and bearer token:

```env
MEM0_OSS_MCP_URL=https://<bridge-host>/mcp
MEM0_OSS_MCP_TOKEN=change-me
```

Clients configure only this MCP URL and bearer token. `MEM0_SIDECAR_*`
variables belong to the bridge operator and must not appear in generated
Codex, OpenCode, Cursor, Claude, Hermes, or other client configuration.

For Codex Desktop, generate a local plugin instance instead. Pass the bridge
endpoint and token at install time; the installer writes the token to a local
private dotenv file, while the generated MCP config stores only the URL,
token variable name, and env-file path. This avoids requiring custom
environment variables in the Codex process. The recommended shell flow reads
the token from stdin so it does not appear in process listings:

```bash
printf '%s\n' "$MEM0_OSS_MCP_TOKEN" | \
  python3 plugins/mem0-oss/scripts/install_codex_plugin.py \
  --url https://<bridge-host>/mcp \
  --token-stdin \
  --install
```

The installer writes a local marketplace under `~/.mem0-oss-mcp/codex-plugins`
and rewrites only the generated copy. Token values passed with `--token-stdin`
or `--token` are stored in
`~/.mem0-oss-mcp/codex-plugins/env/<plugin-name>.env` with owner-only
permissions. You can still pass `--env-file /path/to/bridge.env` to choose the
dotenv location yourself.

If you omit `--env-file`, the installer preserves the direct MCP HTTP transport
and Codex must receive `MEM0_OSS_MCP_TOKEN` in its process environment before a
new thread starts.

For the full official Mem0 Codex plugin experience, including skills and
lifecycle hooks, initialize the official Mem0 submodule and generate from it:

```bash
git submodule update --init --depth 1 third_party/mem0

printf '%s\n' "$MEM0_OSS_MCP_TOKEN" | \
  python3 plugins/mem0-oss/scripts/install_codex_plugin.py \
  --url https://<bridge-host>/mcp \
  --with-hooks \
  --token-stdin \
  --install
```

`--with-hooks` copies the official plugin from
`third_party/mem0/integrations/mem0-plugin` into the generated local marketplace,
adds a small Mem0 OSS compatibility layer, and merges hook commands into
`~/.codex/hooks.json`. For the native `integrations/codex-plugin` layout,
built-in runtime defaults (`min_query_chars=30`, `idle_flush_seconds=900`,
`auto_flush=true`) sit at the lowest configuration layer without shell prefixes
in `hooks.json`, so workspace `.mem0.config.json` and `connection.json`
(`defaults` / `workspaces`) settings are never shadowed while explicit
environment variables still take top precedence. The repository does not
vendor official hook files; to upgrade them, update the submodule commit and
rerun the installer. The generated full plugin also replaces upstream
`/mem0:dream` with an OSS manual-trigger variant that refuses incomplete
listings and requires confirmation before changes.

Example workspace `.mem0.config.json` (searched upward from `cwd`, stopping at
`$HOME` inclusive):

```json
{
  "app_id": "ggen",
  "agent_id": "ggen-main",
  "auto_flush": true,
  "write_filter_regex": ["^AP:\\s*\\d+", "\\[six-lock\\]"],
  "recall": { "limit": 5, "l1_top_k": 2, "l0_max_chars": 60 }
}
```

Example `connection.json` `"workspaces"` section (object map or list of rules):

```json
{
  "url": "https://mem0.example.com/mcp",
  "env_file": "credentials.env",
  "defaults": { "auto_flush": true },
  "workspaces": {
    "~/.orca/bots/ggen*": {
      "app_id": "ggen",
      "agent_id": "ggen-bot",
      "auto_flush": false
    }
  }
}
```

To use a custom token variable or plugin id:

```bash
printf '%s\n' "$MEM0_HOME_MCP_TOKEN" | \
  python3 plugins/mem0-oss/scripts/install_codex_plugin.py \
  --name mem0-home \
  --url https://mem0-api.example.com:18443/mcp \
  --token-stdin \
  --token-env-var MEM0_HOME_MCP_TOKEN \
  --with-hooks \
  --install
```

Use `--mcp-transport http` only when you explicitly want Codex to connect to
the HTTP MCP endpoint directly through `bearer_token_env_var`. The default
`--mcp-transport auto` chooses stdio when `--env-file` is present.

## Devin CLI

`scripts/install_devin_plugin.py` generates a native Devin plugin from the
upstream portable Agent Plugins bundle and shared Python core. It provides
the complete OSS MCP tool surface, explicit memory writes and automatic recall.
Remote automatic capture is opt-in with `--auto-capture`; durable write keys
are opt-in with `--durable-writes` for Sidecar-backed bridges.
See [Devin installation and verification](../../docs/devin-plugin.md).

## OpenCode

OpenCode's official Mem0 plugin runs native TypeScript tools and hooks. Generate
a local OSS-compatible copy instead of editing the upstream plugin:

```bash
git submodule update --init --depth 1 third_party/mem0

printf '%s\n' "$MEM0_OSS_MCP_TOKEN" | \
  python3 plugins/mem0-oss/scripts/install_opencode_plugin.py \
  --url https://<bridge-host>/mcp \
  --token-stdin \
  --install
```

The generated copy lives under `~/.mem0-oss-mcp/opencode-plugins/<name>`. The
installer builds it and writes a small loader into
`~/.config/opencode/plugins/<name>.js`, which OpenCode loads on startup. Token
values passed with `--token-stdin` or `--token` are stored in a local private
dotenv file under `~/.mem0-oss-mcp/opencode-plugins/env/`, not in generated
TypeScript source.

The generated plugin defaults to `--auto-capture-mode explicit`, so periodic
message capture is disabled and explicit memory tools remain the write path.
Use `bounded` for every-tenth-message sampling with duplicate and volume limits,
or `legacy` to restore upstream every-third-message capture. Client-side Dream
is disabled by default; pass `--client-dream` only when it is intentionally
required. Runtime `MEM0_OSS_AUTO_CAPTURE_MODE` and `MEM0_DREAM` values override
these generated defaults.
## Pi

`scripts/install_pi_plugin.py` generates the official Pi 0.3.2+ extension with an
MCP adapter. Cursor listing requires bridge 0.1.6+ and Sidecar 0.3.13+.
Upgrade Sidecar, then the bridge, then regenerate/reload the extension.

```bash
printf '%s\n' "$MEM0_OSS_MCP_TOKEN" | \
  python3 plugins/mem0-oss/scripts/install_pi_plugin.py \
  --url http://<mcp-host>:<port>/mcp \
  --token-stdin --install
```

Use `--pi-dir ~/.omo/agent` for omo native; the directory is also embedded as the
runtime config default. Explicit agent-dir environment variables take precedence.
Automatic capture is off by default, project identity follows Git origin, and
recall is hidden message context with a fixed system policy and Senpi preview-safe
registration. Lists return one bounded cursor page with explicit continuation;
status counts the Sidecar index without fetching memory bodies. Tour previews stay
in the UI, and filtered deletion processes one page at a time. ID mutations verify
scope via ID reads.
Tokens remain in a private file outside the package and are bound to its origin.
Regenerate older Core REST copies with an MCP URL/token. See the repository README
for dependency installation, overrides, migration and runtime checks.
