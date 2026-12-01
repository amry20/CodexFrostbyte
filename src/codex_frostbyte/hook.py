"""PreToolUse stdin/stdout JSON hook protocol handler for OpenAI Codex (CLI, VS Code, Desktop App)."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from .config import Config
from .runner import encode_command_b64

_SKIP_CMD_RE = re.compile(
    r"^\s*(?:"
    r"(?:codex-)?frostbyte(?:-codex)?(?:\.exe)?\b"
    r"|python(?:\d+(?:\.\d+)?)?(?:\.exe)?\s+-m\s+codex_frostbyte\b"
    r"|(?:vim|nvim|vi|nano|emacs|less|more|top|htop|btop|ssh|watch)\b"
    r"|(?:python|python3|node|irb|ghci|pwsh|powershell|cmd|bash|sh|zsh)\s*$"
    r"|cd(?:\s|$)"
    r")",
    re.IGNORECASE,
)

_INTERACTIVE_FLAG_RE = re.compile(
    r"(?i)(?:\btail\s+.*-f\b|\bGet-Content\s+.*-Wait\b|\bdocker\s+(?:run|exec)\s+.*-[a-z]*i[a-z]*\b|"
    r"(?:\$env:)?\bFROSTBYTE_BYPASS\s*=\s*['\"]?(?:1|true|yes)['\"]?)"
)


def _quote_cmd_token(token: str) -> str:
    if " " not in token:
        return token
    return f'"{token}"'


def resolve_runner_prefix(runner_override: str | None = None) -> str:
    """Resolve invocation prefix for `codex-frostbyte exec` in updatedInput.command."""
    if runner_override:
        return runner_override
    found = shutil.which("codex-frostbyte") or shutil.which("frostbyte-codex")
    if found:
        return Path(found).stem if os.name == "nt" else Path(found).name
    exe = sys.executable
    if " " in exe:
        if os.name == "nt":
            return f'& "{exe}" -m codex_frostbyte'
        return f'"{exe}" -m codex_frostbyte'
    return f"{exe} -m codex_frostbyte"


def should_skip_command(cmd: str) -> bool:
    """Return True if the command must not be wrapped by codex-frostbyte."""
    stripped = cmd.strip()
    if not stripped:
        return True
    if _SKIP_CMD_RE.match(stripped) or _INTERACTIVE_FLAG_RE.search(stripped):
        return True
    return False


def process_hook_payload(
    payload: dict[str, Any],
    *,
    config: Config | None = None,
    runner_prefix: str | None = None,
) -> dict[str, Any] | None:
    """Evaluate a Codex PreToolUse JSON payload.

    Returns a hookSpecificOutput dict when rewriting `Bash`, or None to allow as-is.
    """
    cfg = config or Config.from_env()
    if cfg.bypass:
        return None

    event_name = payload.get("hook_event_name")
    if event_name and event_name != "PreToolUse":
        return None

    tool_name = str(payload.get("tool_name", ""))
    if tool_name != "Bash":
        return None

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None

    cmd = str(tool_input.get("command", ""))
    if should_skip_command(cmd):
        return None

    prefix = resolve_runner_prefix(runner_prefix)
    b64 = encode_command_b64(cmd)
    session_id = str(payload.get("session_id", "")).strip()
    sid_flag = f" --sid {session_id}" if re.fullmatch(r"[A-Za-z0-9_-]{4,64}", session_id) else ""

    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {
                "command": f"{prefix} exec{sid_flag} --b64 {b64}",
            },
        }
    }


def handle_hook_stdin(raw_input: str, *, config: Config | None = None) -> str:
    """Parse raw stdin JSON (stripping optional UTF-8 BOM) and return JSON output or empty string."""
    cleaned = raw_input.lstrip("\ufeff").strip()
    if not cleaned:
        return ""
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    result = process_hook_payload(payload, config=config)
    if result is None:
        return ""
    return json.dumps(result)
