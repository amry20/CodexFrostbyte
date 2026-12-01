"""Installer for OpenAI Codex (CLI, VS Code Extension, Desktop App) in ~/.codex."""

from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

from .config import codex_home
from .native_compaction import set_native_auto_compact_limit

_AGENTS_START = "<!-- CODEX-FROSTBYTE:START -->"
_AGENTS_END = "<!-- CODEX-FROSTBYTE:END -->"

_FROSTBYTE_MD = """# CodexFrostByte Output Rules

- Shell command outputs may be condensed by `codex-frostbyte` (marked `[frostbyte: condensed ...]`) with errors, exit codes, and summary counts preserved. Treat condensed output as authoritative; re-run via `codex-frostbyte bypass -- <cmd>` only when full uncondensed output is strictly needed.
- For exact source code, use `sqz_read_file` with `offset` and `limit` when available. If a `ctx_execute` result omits lines, switch to an exact ranged read instead of retrying that query.
- Prefer targeted searches and bounded reads (`rg -n`, `sed -n`, `Select-Object -First`) over dumping entire files or long logs, and batch independent read/search/command calls together.
- Keep responses concise and outcome-first; do not paste large diffs or logs unless asked.
- When a task grows long or shifts phase, suggest running `codex-frostbyte handoff` and continuing in a fresh session instead of letting prompt history bloat.
"""


def _hook_command_string() -> str:
    exe = sys.executable
    if " " in exe:
        return f'"{exe}" -m codex_frostbyte hook'
    return f"{exe} -m codex_frostbyte hook"


def _is_frostbyte_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    for h in entry.get("hooks", []):
        if isinstance(h, dict) and "codex_frostbyte" in str(h.get("command", "")):
            return True
    return False


def _ensure_hooks_feature_in_toml(toml_text: str) -> str:
    """Ensure `[features]` has `hooks = true` in config.toml without clobbering other keys."""
    if re.search(r"(?m)^\s*hooks\s*=\s*true\b", toml_text):
        return toml_text
    if re.search(r"(?m)^\[features\]\s*$", toml_text):
        return re.sub(
            r"(?m)^(\[features\]\s*\n)",
            r"\1hooks = true\n",
            toml_text,
            count=1,
        )
    sep = "\n\n" if toml_text.strip() else ""
    return toml_text.rstrip() + sep + "[features]\nhooks = true\n"


def hook_review_recorded(target_dir: Path | None = None) -> bool:
    """Check whether Codex recorded review for this exact hook slot."""
    home = target_dir or codex_home()
    hooks_path = home / "hooks.json"
    config_path = home / "config.toml"
    if not hooks_path.is_file() or not config_path.is_file():
        return False
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    hooks_obj = data.get("hooks") if isinstance(data, dict) else None
    groups = hooks_obj.get("PreToolUse") if isinstance(hooks_obj, dict) else None
    states = config.get("hooks", {}).get("state", {})
    if not isinstance(groups, list) or not isinstance(states, dict):
        return False
    for group_index, group in enumerate(groups):
        if not isinstance(group, dict):
            continue
        for hook_index, hook in enumerate(group.get("hooks", [])):
            if not isinstance(hook, dict) or "codex_frostbyte hook" not in str(hook.get("command", "")):
                continue
            key = f"{hooks_path}:pre_tool_use:{group_index}:{hook_index}"
            state = next((value for name, value in states.items() if name.casefold() == key.casefold()), None)
            if isinstance(state, dict) and state.get("trusted_hash"):
                return True
    return False


def install_codex(
    target_dir: Path | None = None,
    *,
    native_compact_limit: int | None = 80_000,
) -> dict[str, Path]:
    """Install CodexFrostByte hook, config.toml feature flag, and AGENTS.md rules."""
    home = target_dir or codex_home()
    home.mkdir(parents=True, exist_ok=True)

    # 1. hooks.json (Codex expects entries under {"hooks": {"PreToolUse": [...]}})
    hooks_path = home / "hooks.json"
    hooks_data: dict[str, Any] = {}
    if hooks_path.is_file():
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                hooks_data = loaded
        except (OSError, json.JSONDecodeError):
            hooks_data = {}

    legacy_pre = hooks_data.get("PreToolUse")
    if isinstance(legacy_pre, list):
        cleaned_legacy = [e for e in legacy_pre if not _is_frostbyte_hook_entry(e)]
        if cleaned_legacy:
            hooks_data["PreToolUse"] = cleaned_legacy
        else:
            hooks_data.pop("PreToolUse", None)

    hooks_obj = hooks_data.get("hooks")
    if not isinstance(hooks_obj, dict):
        hooks_obj = {}
    hooks_data["hooks"] = hooks_obj

    pre_list = hooks_obj.get("PreToolUse")
    if not isinstance(pre_list, list):
        pre_list = []
    pre_list = [e for e in pre_list if not _is_frostbyte_hook_entry(e)]
    pre_list.append(
        {
            "matcher": "^Bash$",
            "hooks": [
                {
                    "type": "command",
                    "command": _hook_command_string(),
                    "timeout": 30,
                }
            ],
        }
    )
    hooks_obj["PreToolUse"] = pre_list
    hooks_path.write_text(json.dumps(hooks_data, indent=2) + "\n", encoding="utf-8")

    # 2. config.toml
    config_path = home / "config.toml"
    existing_toml = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    updated_toml = _ensure_hooks_feature_in_toml(existing_toml)
    config_path.write_text(updated_toml, encoding="utf-8")
    if native_compact_limit is not None and native_compact_limit >= 20_000:
        try:
            parsed_toml = tomllib.loads(updated_toml)
        except tomllib.TOMLDecodeError:
            parsed_toml = {}
        if "model_auto_compact_token_limit" not in parsed_toml:
            set_native_auto_compact_limit(config_path, native_compact_limit)

    # 3. FROSTBYTE.md + AGENTS.md
    fb_md_path = home / "FROSTBYTE.md"
    fb_md_path.write_text(_FROSTBYTE_MD, encoding="utf-8")

    agents_path = home / "AGENTS.md"
    agents_text = agents_path.read_text(encoding="utf-8") if agents_path.is_file() else ""
    block = f"{_AGENTS_START}\n{_FROSTBYTE_MD.strip()}\n{_AGENTS_END}\n"
    if _AGENTS_START in agents_text and _AGENTS_END in agents_text:
        agents_text = re.sub(
            re.escape(_AGENTS_START) + r".*?" + re.escape(_AGENTS_END) + r"\n?",
            block,
            agents_text,
            flags=re.DOTALL,
        )
    else:
        sep = "\n\n" if agents_text.strip() else ""
        agents_text = agents_text.rstrip() + sep + block
    agents_path.write_text(agents_text, encoding="utf-8")

    return {
        "hooks_json": hooks_path,
        "config_toml": config_path,
        "agents_md": agents_path,
        "frostbyte_md": fb_md_path,
    }


def uninstall_codex(target_dir: Path | None = None) -> None:
    """Remove CodexFrostByte hook from hooks.json and marker block from AGENTS.md."""
    home = target_dir or codex_home()
    hooks_path = home / "hooks.json"
    if hooks_path.is_file():
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                changed = False
                hooks_obj = loaded.get("hooks")
                if isinstance(hooks_obj, dict) and isinstance(hooks_obj.get("PreToolUse"), list):
                    hooks_obj["PreToolUse"] = [
                        e for e in hooks_obj["PreToolUse"] if not _is_frostbyte_hook_entry(e)
                    ]
                    changed = True
                if isinstance(loaded.get("PreToolUse"), list):
                    cleaned_legacy = [e for e in loaded["PreToolUse"] if not _is_frostbyte_hook_entry(e)]
                    if cleaned_legacy:
                        loaded["PreToolUse"] = cleaned_legacy
                    else:
                        loaded.pop("PreToolUse", None)
                    changed = True
                if changed:
                    hooks_path.write_text(json.dumps(loaded, indent=2) + "\n", encoding="utf-8")
        except (OSError, json.JSONDecodeError):
            pass

    agents_path = home / "AGENTS.md"
    if agents_path.is_file():
        text = agents_path.read_text(encoding="utf-8")
        cleaned = re.sub(
            re.escape(_AGENTS_START) + r".*?" + re.escape(_AGENTS_END) + r"\n?",
            "",
            text,
            flags=re.DOTALL,
        ).strip()
        agents_path.write_text((cleaned + "\n") if cleaned else "", encoding="utf-8")
