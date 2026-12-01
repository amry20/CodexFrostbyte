"""Session handoff summary generator and Codex rollout JSONL reader."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .config import codex_home
from .content_filters import classify_tool_output, extract_command_from_args

_BOILERPLATE_PREFIXES = (
    "# AGENTS.md instructions",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<external_codex_apps_",
    "<turn_aborted>",
    "<permissions instructions>",
)

_FILE_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s\"'`<>|()]+|(?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,8}|[\w.-]+\.(?:py|ts|tsx|js|jsx|json|toml|md|bat|ps1|sh|yaml|yml|html|css))"
)
_PATCH_FILE_RE = re.compile(r"\*\*\* (?:Update|Add|Delete) File:\s*(.+)")
_REMAINING_HINT_RE = re.compile(
    r"\b(?:next|remaining|todo|pending|still need|belum|tersisa|selanjutnya|lanjut|follow-?up)\b",
    re.IGNORECASE,
)


def _extract_message_text(content: Any) -> str:
    """Flatten Codex message content blocks into clean plain text."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            text = item.strip()
            if text:
                parts.append(text)
        elif isinstance(item, dict):
            text = item.get("text") or item.get("content") or ""
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    return "\n".join(parts).strip()


def _is_boilerplate(text: str) -> bool:
    """Return True when text is injected Codex system/environment scaffolding."""
    stripped = text.lstrip()
    if not stripped:
        return True
    if any(stripped.startswith(prefix) for prefix in _BOILERPLATE_PREFIXES):
        return True
    if stripped.startswith("<") and "</" in stripped and len(stripped.splitlines()) > 4:
        first_tag = stripped.split(">", 1)[0]
        if any(
            tag in first_tag
            for tag in ("environment_context", "INSTRUCTIONS", "external_codex", "permissions")
        ):
            return True
    return False


def _extract_files_from_text(text: str, out: list[str], seen: set[str]) -> None:
    """Collect plausible workspace/code file paths from free text or patch blocks."""
    normalized = text.replace("\\\\", "\\")
    for match in _PATCH_FILE_RE.findall(normalized):
        path = match.strip().strip("\"'`")
        if path and path not in seen:
            seen.add(path)
            out.append(path)
    for match in _FILE_PATH_RE.findall(normalized):
        path = match.strip().rstrip(".,:;)")
        if not path or "://" in path or path.startswith("http"):
            continue
        if len(path) < 3 or len(path) > 180:
            continue
        if path not in seen:
            seen.add(path)
            out.append(path)


def _compact_lines(text: str, *, max_items: int = 5, max_item_chars: int = 180) -> list[str]:
    """Extract concise non-empty bullet/sentence snippets from message text."""
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("```"):
            continue
        line = re.sub(r"^(?:[-•]\s*|\*(?!\*)\s*)", "", line)
        line = re.sub(r"\s+", " ", line).strip()
        if len(line) < 4:
            continue
        if len(line) > max_item_chars:
            line = line[: max_item_chars - 3].rstrip() + "..."
        if line not in lines:
            lines.append(line)
        if len(lines) >= max_items:
            break
    return lines


def find_latest_session(
    sessions_root: Path | None = None,
    session_id: str | None = None,
) -> Path | None:
    """Locate the newest Codex rollout JSONL file, optionally matching session_id."""
    root = sessions_root or (codex_home() / "sessions")
    if not root.exists():
        return None

    candidates = [p for p in root.rglob("*.jsonl") if p.is_file()]
    if not candidates:
        return None

    if session_id:
        by_name = [p for p in candidates if session_id in p.name]
        if by_name:
            by_name.sort(key=lambda p: (p.stat().st_mtime, str(p)), reverse=True)
            return by_name[0]
        # Fallback: inspect session_meta line in recent files
        candidates.sort(key=lambda p: (p.stat().st_mtime, str(p)), reverse=True)
        for path in candidates[:30]:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    first = fh.readline()
                if not first:
                    continue
                rec = json.loads(first)
                if rec.get("type") == "session_meta":
                    if rec.get("payload", {}).get("id") == session_id:
                        return path
            except Exception:
                continue
        return None

    candidates.sort(key=lambda p: (p.stat().st_mtime, str(p)), reverse=True)
    return candidates[0]


def read_session_telemetry(session_path: Path) -> dict[str, Any]:
    """Stream a Codex session JSONL file and extract decisions, files, and quota/token usage."""
    session_id = session_path.stem
    cwd = ""
    started_at = ""
    user_messages: list[str] = []
    assistant_messages: list[str] = []
    task_complete_messages: list[str] = []
    files: list[str] = []
    seen_files: set[str] = set()
    read_counts: dict[str, int] = {}
    compactions = 0
    pending_compacted = 0
    token_usage: dict[str, int] = {}
    rate_limits: dict[str, Any] = {}

    if not session_path.is_file():
        return {
            "session_id": session_id,
            "path": str(session_path),
            "cwd": cwd,
            "started_at": started_at,
            "user_messages": user_messages,
            "assistant_messages": assistant_messages,
            "task_complete_messages": task_complete_messages,
            "files": files,
            "compactions": compactions,
            "total_token_usage": token_usage,
            "rate_limits": rate_limits,
        }

    with session_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue

            rec_type = rec.get("type")
            payload = rec.get("payload")
            if not isinstance(payload, dict):
                payload = {}

            if rec_type == "session_meta":
                session_id = str(payload.get("id") or session_id)
                cwd = str(payload.get("cwd") or cwd)
                started_at = str(payload.get("timestamp") or started_at)
                continue

            if rec_type == "compacted":
                compactions += 1
                pending_compacted += 1
                continue

            if rec_type == "event_msg":
                ev_type = payload.get("type")
                if ev_type == "context_compacted":
                    if pending_compacted > 0:
                        pending_compacted -= 1
                    else:
                        compactions += 1
                elif ev_type == "token_count":
                    info = payload.get("info")
                    if isinstance(info, dict):
                        total = info.get("total_token_usage")
                        if isinstance(total, dict):
                            token_usage = {
                                "input_tokens": int(total.get("input_tokens") or 0),
                                "cached_input_tokens": int(total.get("cached_input_tokens") or 0),
                                "output_tokens": int(total.get("output_tokens") or 0),
                                "reasoning_output_tokens": int(total.get("reasoning_output_tokens") or 0),
                                "total_tokens": int(total.get("total_tokens") or 0),
                            }
                    rl = payload.get("rate_limits")
                    if isinstance(rl, dict) and rl:
                        rate_limits = rl
                elif ev_type == "task_complete":
                    last_msg = payload.get("last_agent_message")
                    if isinstance(last_msg, str) and last_msg.strip():
                        task_complete_messages.append(last_msg.strip())
                        _extract_files_from_text(last_msg, files, seen_files)
                elif ev_type == "user_message":
                    msg = payload.get("message")
                    if isinstance(msg, str) and not _is_boilerplate(msg):
                        user_messages.append(msg.strip())
                        _extract_files_from_text(msg, files, seen_files)
                continue

            if rec_type == "response_item":
                item_type = payload.get("type")
                if item_type == "message":
                    role = payload.get("role")
                    text = _extract_message_text(payload.get("content"))
                    if not text or _is_boilerplate(text):
                        continue
                    if role == "user":
                        user_messages.append(text)
                        _extract_files_from_text(text, files, seen_files)
                    elif role == "assistant":
                        assistant_messages.append(text)
                        _extract_files_from_text(text, files, seen_files)
                elif item_type in {"function_call", "custom_tool_call"}:
                    tool_name = str(payload.get("name") or "")
                    args_raw = payload.get("arguments") or payload.get("input") or ""
                    args_text = args_raw if isinstance(args_raw, str) else json.dumps(args_raw, ensure_ascii=False)
                    if args_text:
                        _extract_files_from_text(args_text, files, seen_files)
                    cmd = extract_command_from_args(tool_name, args_raw)
                    kind = classify_tool_output("", tool_name=tool_name, command=cmd)
                    if kind == "file" or tool_name.lower() in {"read_file", "view_file", "read", "cat"}:
                        targets: list[str] = []
                        _extract_files_from_text(cmd or args_text, targets, set())
                        if targets:
                            norm = targets[0].replace("\\", "/").lower()
                            read_counts[norm] = read_counts.get(norm, 0) + 1

    # Deduplicate adjacent identical user/assistant messages produced across event_msg & response_item
    dedup_users: list[str] = []
    for m in user_messages:
        if not dedup_users or dedup_users[-1] != m:
            dedup_users.append(m)

    reread_targets = [p for p, cnt in read_counts.items() if cnt > 1]
    reread_count = sum(cnt - 1 for cnt in read_counts.values() if cnt > 1)

    return {
        "session_id": session_id,
        "path": str(session_path),
        "cwd": cwd,
        "started_at": started_at,
        "user_messages": dedup_users,
        "assistant_messages": assistant_messages,
        "task_complete_messages": task_complete_messages,
        "files": files,
        "reread_count": reread_count,
        "reread_targets": reread_targets,
        "compactions": compactions,
        "total_token_usage": token_usage,
        "rate_limits": rate_limits,
    }


def build_handoff_summary(
    session_path: Path | None = None,
    *,
    max_chars: int = 1800,
    sessions_root: Path | None = None,
    session_id: str | None = None,
) -> str:
    """Build a compact Markdown handoff note for starting a fresh Codex session."""
    target = session_path or find_latest_session(sessions_root=sessions_root, session_id=session_id)
    if target is None or not target.is_file():
        return (
            "# Session Handoff\n"
            "No Codex session JSONL found yet. Start a fresh session and describe the next task directly."
        )

    info = read_session_telemetry(target)
    users = info["user_messages"]
    summary_sources = info["task_complete_messages"] or info["assistant_messages"]

    goal = "(not detected)"
    if users:
        latest_goal = re.sub(r"\s+", " ", users[-1]).strip()
        goal = latest_goal[:240] + ("..." if len(latest_goal) > 240 else "")

    decisions: list[str] = []
    remaining: list[str] = []
    for msg in summary_sources[-3:]:
        for snippet in _compact_lines(msg, max_items=6, max_item_chars=160):
            if _REMAINING_HINT_RE.search(snippet):
                if snippet not in remaining:
                    remaining.append(snippet)
            elif snippet not in decisions:
                decisions.append(snippet)

    if not remaining and len(users) > 1:
        # Include recent follow-up prompt hint if no explicit remaining bullet existed
        tail_user = re.sub(r"\s+", " ", users[-1]).strip()
        if len(tail_user) > 140:
            tail_user = tail_user[:137] + "..."
        remaining.append(f"Continue from latest request: {tail_user}")

    files = info["files"][:10]
    usage = info["total_token_usage"]
    primary_rl = (info["rate_limits"] or {}).get("primary") or {}

    def _render_summary(d_lim: int, f_lim: int, r_lim: int) -> str:
        lines: list[str] = [
            f"# Session Handoff (`{info['session_id']}`)",
            f"- **Workspace**: `{info['cwd']}`" if info["cwd"] else "- **Workspace**: (unknown)",
            f"- **Latest Goal**: {goal}",
            "",
            "## Decisions & Completed Work",
        ]
        if decisions:
            lines.extend(f"- {d}" for d in decisions[:d_lim])
        else:
            lines.append("- (No assistant summary recorded yet)")

        lines.append("")
        lines.append("## Important Files")
        if files:
            lines.extend(f"- `{f}`" for f in files[:f_lim])
        else:
            lines.append("- (None detected)")

        lines.append("")
        lines.append("## Remaining Work")
        if remaining:
            lines.extend(f"- {r}" for r in remaining[:r_lim])
        else:
            lines.append("- Define the next bounded sub-task and execute in this fresh session.")

        stats_bits: list[str] = [f"compactions={info['compactions']}"]
        if usage:
            stats_bits.append(
                f"tokens(in={usage.get('input_tokens', 0):,}, cached={usage.get('cached_input_tokens', 0):,}, out={usage.get('output_tokens', 0):,})"
            )
        if isinstance(primary_rl, dict) and primary_rl.get("used_percent") is not None:
            stats_bits.append(f"5h_quota_used={primary_rl.get('used_percent')}%")

        lines.append("")
        lines.append(f"## Context Telemetry: {', '.join(stats_bits)}")
        return "\n".join(lines).strip()

    text = _render_summary(5, 10, 4)
    if max_chars > 80 and len(text) > max_chars:
        for d_lim, f_lim, r_lim in ((3, 6, 3), (2, 4, 2)):
            candidate = _render_summary(d_lim, f_lim, r_lim)
            text = candidate
            if len(text) <= max_chars:
                break
    if max_chars > 80 and len(text) > max_chars:
        lines_trimmed = text[: max_chars - 32].rsplit("\n", 1)[0].rstrip()
        text = lines_trimmed + "\n\n[trimmed to max_chars]"
    return text
