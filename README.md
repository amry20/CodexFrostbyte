# CodexFrostByte (`codex-frostbyte`)

Zero-dependency token-saving suite for **OpenAI Codex** (Codex CLI, Codex VS Code Extension, and Codex Desktop App), modeled after `Antigravity_Frostbyte`.

## Architecture (2 Layers)

1. **Layer 1 — `PreToolUse` Hook & Deterministic Condenser (`Bash`)**
   - Intercepts `Bash` tool calls via `~/.codex/hooks.json` (`hookSpecificOutput.updatedInput.command`).
   - Strips ANSI escapes, carriage-return spinners, and PowerShell CLIXML noise; deduplicates repeated lines; summarizes JSON/JSONL; and applies head+tail truncation keeping errors and test summaries.
   - Includes a 300s TTL cache for safe read-only commands.
2. **Layer 2 — MITM Responses API Prefix Summarizer**
   - Intercepts HTTP and WebSocket `/responses` traffic (`chatgpt.com/backend-api/codex/responses` and `api.openai.com/v1/responses`).
   - Condenses old `function_call_output` and large `message` items in multi-item history while preserving `reasoning` and `function_call` items verbatim.
   - Condenses oversized tool outputs in `previous_response_id` continuations, including large batches.
   - Optional server-side compaction adds `context_management` only to public `api.openai.com/v1/responses` create requests. ChatGPT Codex Responses Lite rejects it (`X-OpenAI-Internal-Codex-Responses-Lite does not support server-side compaction`), so this proxy never injects the field there.
   - Optional history rewriting freezes condensed prefixes via `FrozenPrefixStore`. The cache survives proxy restarts at `~/.codex/frostbyte/cache/frozen-prefixes.json` when `FROSTBYTE_CACHE=1`; it contains request content in plaintext. Set `FROSTBYTE_CACHE=0` to keep prefixes in memory only.
   - Live Web Monitor Dashboard (`http://127.0.0.1:8788/`) uses the AntigravityFrostByte layout with Codex-specific metrics. Windows Job Object supervises `mitmdump` on `:8083`.

## Quick Start (Windows 1-Click)

1. **Install**: Double-click `Install-CodexFrostByte.bat`
   - Installs `codex-frostbyte` in editable mode (with automatic `PIP_TRUSTED_HOST` and `--no-build-isolation` fallbacks), checks `mitmproxy`, configures `~/.codex/hooks.json`, `~/.codex/config.toml` (`[features] hooks = true`), and `~/.codex/AGENTS.md`, and runs `doctor`.
   - If installing manually with `pip install --no-build-isolation -e .` on Python 3.11, ensure `wheel` (`pip install wheel`) and `setuptools>=68` are installed first.
    - Review and trust the local hook via `/hooks`; Codex does not run untrusted hooks. `doctor` checks installation, while a live `exec` ledger event confirms execution.
2. **Run Monitor & MITM Proxy**: Double-click `Start-CodexFrostByte.bat`
   - Starts `mitmdump` on `127.0.0.1:8083` and opens the Web Dashboard at `http://127.0.0.1:8788/`.
3. **Route Codex CLI / VS Code Extension / Codex Desktop App through MITM** (optional Layer 2):
   - Double-click `Start-Codex-With-Proxy.bat` (auto-starts `Start-CodexFrostByte.bat` if `:8083` is offline, shows pre-launch & post-launch `status`, sets `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, `NODE_EXTRA_CA_CERTS`, and `SSL_CERT_FILE`, and lets you launch VS Code, Codex Desktop App, PowerShell, or the Web Monitor Dashboard).

## CLI Commands

```powershell
codex-frostbyte install     # Install hooks.json, config.toml [features] hooks=true, and AGENTS.md
codex-frostbyte uninstall   # Remove CodexFrostByte entries from ~/.codex
codex-frostbyte doctor      # Verify installation, hooks, mitmdump, and CA certificate
codex-frostbyte trust-cert  # Install MITM CA cert into Windows CurrentUser\Root (needed for VS Code)
codex-frostbyte status      # Show live MITM (:8083), Dashboard (:8788), CA cert, hooks, and process status
codex-frostbyte stats       # Print cumulative token savings from ledger.jsonl
codex-frostbyte serve       # Run single-window MITM proxy (:8083) + Web Dashboard (:8788)
codex-frostbyte bypass -- <cmd>  # Run a command without condensing
```

## Environment Variables

- `CODEX_HOME`: Override Codex config directory (default `~/.codex`)
- `FROSTBYTE_MAX_BYTES`: Condenser byte limit (default `4096`)
- `FROSTBYTE_CACHE`: Enable command TTL cache and persistent prefix cache (`1`/`0`, default `1`)
- `FROSTBYTE_CACHE_DIR`: Cache directory (default `~/.codex/frostbyte/cache`)
- `FROSTBYTE_CACHE_TTL`: Cache TTL in seconds (default `300`)
- `FROSTBYTE_CODEX_MITM_PORT`: Default MITM port (default `8083`)
- `FROSTBYTE_BYPASS`: Set `1` to pass all commands/payloads through untouched
- `FROSTBYTE_SERVER_COMPACT_THRESHOLD`: Set a token threshold of at least `20000` to request server-side compaction on Responses create calls (example: `80000`); default `0` (off). Set before starting the proxy, then restart it. This requests compaction; it does not guarantee lower 5-hour quota usage.

Persistent alternative: set `[compaction] server_compact_threshold = 80000` in `~/.codex/frostbyte/config.toml`, then restart the proxy. `FROSTBYTE_SERVER_COMPACT_THRESHOLD` overrides this file; set the value to `0` to disable it. This setting has no effect on ChatGPT Codex Responses Lite; use Codex's own compaction there.

History rewriting is on by default to reduce total input. To preserve provider prompt caching instead, set `[compaction] rewrite_cached_history = false` in the same config file, or set `FROSTBYTE_REWRITE_CACHED_HISTORY=0`, then restart the proxy. Rewriting can lower total `prompt_tokens` while increasing uncached input. Compare actual provider `prompt_tokens`, `cached_tokens`, and account usage; ledger byte-based token savings are only estimates.

Optional cache-routing experiment: set `[cache] stable_prompt_cache_key = true` in the same config file and restart the proxy. This replaces an existing `prompt_cache_key` with a stable, model-scoped value across sessions; it never adds the field when absent and never changes prompt content. Exact prefix matching still controls cache hits. Disable with `false` or `FROSTBYTE_STABLE_PROMPT_CACHE_KEY=0` if cached-token usage does not improve or the endpoint rejects it.

For Codex Responses Lite, run `codex-frostbyte native-compact --limit 30000` instead. This sets Codex's own `model_auto_compact_token_limit` in `~/.codex/config.toml`, preserving a timestamped backup. Restart Codex or start a new session. A lower limit can reduce repeated long prompts but adds compaction calls and can omit older details; compare actual token usage and 5-hour quota before and after rather than treating the threshold as guaranteed savings.
