"""Level 1 deterministic output condenser for AntigravityFrostByte."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .content_filters import (
    classify_tool_output,
    filter_diff_output,
    filter_file_output,
    filter_log_output,
    filter_search_output,
)

# CSI, OSC, and 2-byte ESC sequences
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]"
)

# PowerShell CLIXML stream pattern
_CLIXML_HEADER_RE = re.compile(r"^#<\s*CLIXML\b", re.IGNORECASE)
_CLIXML_TAG_RE = re.compile(r"<[^>]+>")
_CLIXML_HEX_ESCAPE_RE = re.compile(r"_x[0-9a-fA-F]{4}_")


_SIGNAL_RE = re.compile(
    r"(?i)"
    r"(?:\b(?:error|err|fatal|panic|exception|traceback|failed|failure|assert(?:ion)?error|"
    r"syntaxerror|typeerror|valueerror|keyerror|importerror|modulenotfounderror|"
    r"exit\s+(?:code|status)\s*:?\s*-?\d+|exited\s+with(?:\s+code)?\s+-?\d+|"
    r"command\s+failed|segmentation\s+fault|core\s+dumped)\b"
    r"|^\s*(?:E\s+|!+\s|FAIL\b|ERROR\b|FATAL\b|WARN(?:ING)?\b|Caused by:|File \"[^\"]+\", line \d+)"
    r"|\b\d+\s+(?:passed|failed|skipped|errors?|warnings?|xfailed|xpassed)\b"
    r"|\bRan\s+\d+\s+tests?\s+in\b"
    r"|\bTests?\s*:\s*\d+)"
)

_ERROR_KEY_RE = re.compile(
    r"(?i)^(?:err(?:or)?s?|exception|traceback|stack|fail(?:ed|ure|ures)?|warn(?:ing)?s?|status|exit_?code|code)$"
)


@dataclass(frozen=True)
class CondenseResult:
    """Output and metrics produced by condensing raw text."""

    text: str
    raw_bytes: int
    out_bytes: int
    raw_lines: int
    out_lines: int
    omitted_lines: int
    est_tokens_saved: int
    strategy: str
    condensed: bool


def _decode_clixml_escapes(match: re.Match[str]) -> str:
    code = int(match.group(0)[2:6], 16)
    return chr(code)


def strip_clixml(text: str) -> str:
    """Extract human-readable error/output streams from PowerShell CLIXML XML wrappers."""
    if "#< CLIXML" not in text and "#<CLIXML" not in text:
        return text

    lines: list[str] = []
    in_clixml = False
    for line in text.splitlines():
        if _CLIXML_HEADER_RE.match(line.strip()):
            in_clixml = True
            continue
        if in_clixml:
            stripped = line.strip()
            if not stripped:
                continue
            # Extract text from error strings <S S="Error">...</S> or warning <S S="Warning">
            error_matches = re.findall(r'<S\s+S="(?:Error|Warning|Information)">([^<]*)</S>', line, re.IGNORECASE)
            if error_matches:
                for chunk in error_matches:
                    decoded = _CLIXML_HEX_ESCAPE_RE.sub(_decode_clixml_escapes, chunk)
                    for sub in decoded.splitlines():
                        if sub.strip():
                            lines.append(sub.strip())
                continue
            # If line is purely XML tags or progress records, discard
            if line.startswith("<") and line.endswith(">"):
                continue
            # Strip residual tags if any mixed content
            cleaned = _CLIXML_TAG_RE.sub("", line).strip()
            if cleaned:
                decoded = _CLIXML_HEX_ESCAPE_RE.sub(_decode_clixml_escapes, cleaned)
                lines.append(decoded)
        else:
            lines.append(line)

    return "\n".join(lines)


def strip_ansi(text: str) -> str:
    """Strip ANSI escape sequences and collapse carriage-return progress overwrites."""
    text = strip_clixml(text)
    no_ansi = _ANSI_RE.sub("", text)
    normalized = no_ansi.replace("\r\n", "\n")
    if "\r" not in normalized:
        return normalized
    lines: list[str] = []
    for line in normalized.split("\n"):
        if "\r" in line:
            parts = [p for p in line.split("\r") if p]
            lines.append(parts[-1] if parts else "")
        else:
            lines.append(line)
    return "\n".join(lines)


def _collapse_whitespace_and_dedup(lines: list[str]) -> list[str]:
    """Strip trailing spaces, collapse excessive blank lines, and dedup consecutive lines."""
    out: list[str] = []
    blank_run = 0
    prev_line: str | None = None
    repeat_count = 0

    def _flush_repeats() -> None:
        nonlocal repeat_count
        if repeat_count >= 2:
            out.append(f"  … (repeated {repeat_count} more times)")
        elif repeat_count == 1 and prev_line is not None:
            out.append(prev_line)
        repeat_count = 0

    for raw in lines:
        line = raw.rstrip()
        if not line:
            _flush_repeats()
            prev_line = None
            blank_run += 1
            if blank_run <= 1:
                out.append("")
            continue

        blank_run = 0
        if line == prev_line:
            repeat_count += 1
        else:
            _flush_repeats()
            out.append(line)
            prev_line = line
    _flush_repeats()
    return out


def _contains_error_signal(value: Any, depth: int = 0) -> bool:
    """Detect whether a parsed JSON value carries error/failure signals."""
    if depth > 4:
        return False
    if isinstance(value, dict):
        for k, v in value.items():
            if _ERROR_KEY_RE.match(str(k)) and v not in (None, False, 0, "", [], {}):
                if str(k).lower() == "status" and str(v).lower() in {"ok", "success", "passed", "healthy"}:
                    continue
                if str(k).lower() in {"code", "exit_code", "exitcode"} and v == 0:
                    continue
                return True
            if _contains_error_signal(v, depth + 1):
                return True
        return False
    if isinstance(value, list):
        return any(_contains_error_signal(item, depth + 1) for item in value[:50])
    if isinstance(value, str):
        return bool(_SIGNAL_RE.search(value))
    return False


def _truncate_str(value: str, limit: int = 160) -> str:
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _summarize_json_value(value: Any, max_error_entries: int = 8) -> list[str] | None:
    """Summarize large JSON into keys/counts while preserving error entries."""
    lines: list[str] = []
    if isinstance(value, dict):
        keys = list(value.keys())
        lines.append(f"JSON object ({len(keys)} keys): {', '.join(str(k) for k in keys[:25])}")
        if len(keys) > 25:
            lines.append(f"  … +{len(keys) - 25} more keys")
        error_lines: list[str] = []
        for k, v in value.items():
            if _ERROR_KEY_RE.match(str(k)) or _contains_error_signal(v):
                if isinstance(v, list):
                    err_items = [item for item in v if _contains_error_signal(item)]
                    chosen = err_items[:max_error_entries] if err_items else v[:3]
                    error_lines.append(f"  {k} (list[{len(v)}], showing {len(chosen)}):")
                    for item in chosen:
                        error_lines.append(f"    - {_truncate_str(json.dumps(item, ensure_ascii=False), 240)}")
                else:
                    rendered = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
                    error_lines.append(f"  {k}: {_truncate_str(rendered, 240)}")
            elif isinstance(v, list):
                lines.append(f"  {k}: array[{len(v)}]")
            elif isinstance(v, dict):
                lines.append(f"  {k}: object[{len(v)} keys]")
        if error_lines:
            lines.append("Preserved error/status fields:")
            lines.extend(error_lines[:30])
        return lines

    if isinstance(value, list):
        lines.append(f"JSON array ({len(value)} items)")
        if value and isinstance(value[0], dict):
            sample_keys = list(value[0].keys())[:15]
            lines.append(f"Sample item keys: {', '.join(str(k) for k in sample_keys)}")
        err_items = [item for item in value if _contains_error_signal(item)]
        if err_items:
            lines.append(f"Preserved error entries ({len(err_items)} matching, showing {min(len(err_items), max_error_entries)}):")
            for item in err_items[:max_error_entries]:
                lines.append(f"  - {_truncate_str(json.dumps(item, ensure_ascii=False), 240)}")
        elif value:
            lines.append(f"First item: {_truncate_str(json.dumps(value[0], ensure_ascii=False), 200)}")
            if len(value) > 1:
                lines.append(f"Last item: {_truncate_str(json.dumps(value[-1], ensure_ascii=False), 200)}")
        return lines

    return None


def _try_summarize_json_or_jsonl(text: str) -> tuple[list[str], str] | None:
    stripped = text.strip()
    if not stripped:
        return None

    # 1. Single JSON document
    if (stripped.startswith("{") and stripped.endswith("}")) or (
        stripped.startswith("[") and stripped.endswith("]")
    ):
        try:
            parsed = json.loads(stripped)
            summary = _summarize_json_value(parsed)
            if summary:
                return summary, "json"
        except json.JSONDecodeError:
            pass

    # 2. JSONL / NDJSON stream (tolerates interleaved or trailing plain-text log/warn lines)
    raw_lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if len(raw_lines) >= 4:
        parsed_rows: list[dict[str, Any]] = []
        non_json_lines: list[str] = []
        all_keys: list[str] = []
        seen_keys: set[str] = set()
        for ln in raw_lines:
            if ln.startswith("{") and ln.endswith("}"):
                try:
                    obj = json.loads(ln)
                    if isinstance(obj, dict):
                        parsed_rows.append(obj)
                        for k in obj.keys():
                            ks = str(k)
                            if ks not in seen_keys:
                                seen_keys.add(ks)
                                all_keys.append(ks)
                        continue
                except json.JSONDecodeError:
                    pass
            non_json_lines.append(ln)

        if len(parsed_rows) >= 4 and len(parsed_rows) >= len(raw_lines) * 0.5:
            out: list[str] = [
                f"JSONL stream ({len(parsed_rows)} records); keys: {', '.join(all_keys[:20])}"
            ]
            if len(all_keys) > 20:
                out.append(f"  … +{len(all_keys) - 20} more keys")
            err_rows = [row for row in parsed_rows if _contains_error_signal(row)]
            if err_rows:
                shown_errs = err_rows[-6:] if len(err_rows) > 6 else err_rows
                out.append(
                    f"Preserved error/warning records ({len(err_rows)} total, showing {len(shown_errs)}):"
                )
                for row in shown_errs:
                    out.append(f"  - {_truncate_str(json.dumps(row, ensure_ascii=False), 240)}")
            key_tail_rows = [
                row
                for row in parsed_rows
                if row.get("type") in {"turn.completed", "result", "error"}
                or (
                    isinstance(row.get("item"), dict)
                    and row["item"].get("type") in {"agent_message", "error"}
                )
            ]
            if key_tail_rows:
                out.append("Key completion/message events:")
                for row in key_tail_rows[-4:]:
                    out.append(f"  - {_truncate_str(json.dumps(row, ensure_ascii=False), 240)}")
            else:
                out.append(f"First record: {_truncate_str(json.dumps(parsed_rows[0], ensure_ascii=False), 200)}")
                if len(parsed_rows) > 1:
                    out.append(f"Last record: {_truncate_str(json.dumps(parsed_rows[-1], ensure_ascii=False), 200)}")
            if non_json_lines:
                sig_plain = [ln for ln in non_json_lines if _SIGNAL_RE.search(ln)]
                if sig_plain:
                    out.append(f"Plain-text signals ({len(sig_plain)}):")
                    for ln in sig_plain[:4]:
                        out.append(f"  - {_truncate_str(ln, 200)}")
            return out, "jsonl"

    return None


_DIFF_CMD_RE = re.compile(r"(?i)(?:^|[;&|]\s*)(?:git\s+(?:diff|show)|apply_patch)\b")
_SEARCH_CMD_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*)(?:rg|grep|ag|ack|fd|find|tree|ls|dir|gci|get-childitem|select-string)\b"
)
_LOG_CMD_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*)(?:pytest|(?:python(?:\d+(?:\.\d+)*)?|py(?:\s+-\d+(?:\.\d+)*)?)\s+-m\s+(?:pytest|unittest)|"
    r"unittest|npm\s+test|pnpm\s+test|yarn\s+test|cargo\s+test|go\s+test|jest|vitest|"
    r"git\s+(?:log|status)|docker\s+logs|kubectl\s+logs|tail)\b"
)
_FILE_CMD_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*)(?:cat|type|head|gc|get-content|bat|nl|sed\s+-n)\b"
)


def resolve_command_caps(
    command: str,
    *,
    max_bytes: int = 4096,
    max_lines: int = 60,
    search_max_bytes: int = 2048,
    log_max_bytes: int = 2560,
    file_max_bytes: int = 2560,
) -> tuple[int, int, str]:
    """Return stricter (max_bytes, max_lines, category) caps for noisy command classes."""
    cmd = (command or "").strip()
    if not cmd:
        return max_bytes, max_lines, "default"
    if _DIFF_CMD_RE.search(cmd):
        return max_bytes, max(max_lines, 120), "diff"
    if _SEARCH_CMD_RE.search(cmd):
        return min(max_bytes, search_max_bytes), min(max_lines, 45), "search"
    if _LOG_CMD_RE.search(cmd):
        return min(max_bytes, log_max_bytes), max_lines, "log"
    if _FILE_CMD_RE.search(cmd):
        return min(max_bytes, file_max_bytes), min(max_lines, 50), "file"
    return max_bytes, max_lines, "default"


def _select_head_signal_tail(
    lines: list[str],
    budget_bytes: int,
    max_lines: int | None = None,
) -> tuple[list[str], int]:
    """Keep head, high-signal lines, and tail within budget_bytes and optional max_lines."""
    n = len(lines)
    if n == 0:
        return [], 0

    head_count = min(n, min(20, max(5, n // 5)))
    tail_count = min(n, min(30, max(8, n // 4)))
    if max_lines is not None and max_lines > 0:
        head_count = min(head_count, max(3, max_lines // 3))
        tail_count = min(tail_count, max(5, max_lines // 2))

    selected: set[int] = set(range(0, head_count))
    selected.update(range(max(0, n - tail_count), n))

    # Preserve signal lines in the middle (up to 40 lines to avoid flooding)
    signal_indices = [
        idx for idx in range(head_count, max(head_count, n - tail_count)) if _SIGNAL_RE.search(lines[idx])
    ]
    signal_cap = 40
    if max_lines is not None and max_lines > 0:
        signal_cap = max(0, min(40, max_lines - len(selected) - 2))
    for idx in signal_indices[:signal_cap]:
        selected.add(idx)

    def _render(indices: set[int]) -> tuple[list[str], int]:
        sorted_idx = sorted(indices)
        rendered: list[str] = []
        omitted = 0
        prev = -1
        for idx in sorted_idx:
            if prev != -1 and idx > prev + 1:
                gap = idx - prev - 1
                omitted += gap
                rendered.append(f"… {gap} lines omitted …")
            rendered.append(lines[idx])
            prev = idx
        return rendered, omitted

    rendered, omitted = _render(selected)
    total_bytes = len("\n".join(rendered).encode("utf-8"))
    over_lines = max_lines is not None and max_lines > 0 and len(rendered) > max_lines
    if total_bytes <= budget_bytes and not over_lines:
        return rendered, omitted

    # Progressively trim non-signal middle/head/tail lines until within budget_bytes and max_lines
    head_idx = list(range(0, head_count))
    tail_idx = list(range(max(0, n - tail_count), n))
    sig_set = set(signal_indices[:signal_cap])

    # Shrink head from the end and tail from the start, keeping at least 3 head & 5 tail
    while (total_bytes > budget_bytes or (max_lines is not None and max_lines > 0 and len(rendered) > max_lines)) and (
        len(head_idx) > 3 or len(tail_idx) > 5
    ):
        if len(head_idx) > 3:
            removed = head_idx.pop()
            if removed not in sig_set and removed not in tail_idx:
                selected.discard(removed)
        if len(tail_idx) > 5:
            removed = tail_idx.pop(0)
            if removed not in sig_set and removed not in head_idx:
                selected.discard(removed)
        rendered, omitted = _render(selected)
        total_bytes = len("\n".join(rendered).encode("utf-8"))

    # If still over budget/lines (e.g. many or very long signal lines), drop earlier signals
    if (total_bytes > budget_bytes or (max_lines is not None and max_lines > 0 and len(rendered) > max_lines)) and sig_set:
        for idx in list(sorted(sig_set)):
            selected.discard(idx)
            rendered, omitted = _render(selected)
            total_bytes = len("\n".join(rendered).encode("utf-8"))
            if total_bytes <= budget_bytes and (
                max_lines is None or max_lines <= 0 or len(rendered) <= max_lines
            ):
                break

    # Final hard line clamp if still over max_lines
    if max_lines is not None and max_lines > 0 and len(rendered) > max_lines:
        keep_head = max(2, max_lines // 3)
        keep_tail = max(2, max_lines - keep_head - 1)
        head_part = rendered[:keep_head]
        tail_part = rendered[-keep_tail:] if keep_tail > 0 else []
        dropped = len(rendered) - len(head_part) - len(tail_part)
        rendered = head_part + [f"… {dropped} lines omitted …"] + tail_part
        omitted += dropped
        total_bytes = len("\n".join(rendered).encode("utf-8"))

    # Final hard character clamp on individual lines if still oversized
    if total_bytes > budget_bytes:
        clamped: list[str] = []
        running = 0
        for line in rendered:
            line_b = len((line + "\n").encode("utf-8"))
            if running + line_b > budget_bytes:
                remaining = max(40, budget_bytes - running - 4)
                truncated = line.encode("utf-8")[:remaining].decode("utf-8", errors="ignore") + "…"
                clamped.append(truncated)
                break
            clamped.append(line)
            running += line_b
        omitted = max(omitted, n - len(clamped))
        return clamped, omitted

    return rendered, omitted


def _format_with_header(body: str, raw_bytes: int) -> tuple[str, int, int]:
    """Prepend the frostbyte summary header and compute exact out_bytes and est_tokens_saved."""
    body_bytes = len(body.encode("utf-8"))
    # Two-pass header measurement so header byte count reflects final out_bytes
    est_saved = max(0, (raw_bytes - body_bytes) // 4)
    header = f"[frostbyte: condensed {raw_bytes}→{body_bytes} bytes (~{est_saved} tokens saved)]"
    for _ in range(2):
        full = f"{header}\n{body}" if body else header
        out_bytes = len(full.encode("utf-8"))
        est_saved = max(0, (raw_bytes - out_bytes) // 4)
        header = f"[frostbyte: condensed {raw_bytes}→{out_bytes} bytes (~{est_saved} tokens saved)]"
    full = f"{header}\n{body}" if body else header
    out_bytes = len(full.encode("utf-8"))
    est_saved = max(0, (raw_bytes - out_bytes) // 4)
    return full, out_bytes, est_saved


def condense(
    text: str,
    max_bytes: int = 4096,
    *,
    max_lines: int | None = None,
    kind: str = "",
    command: str = "",
) -> CondenseResult:
    """Condense raw tool/command text deterministically while preserving signals."""
    raw_bytes = len(text.encode("utf-8"))
    raw_lines_list = text.splitlines()
    raw_lines = len(raw_lines_list)

    if raw_bytes == 0:
        return CondenseResult(
            text="",
            raw_bytes=0,
            out_bytes=0,
            raw_lines=0,
            out_lines=0,
            omitted_lines=0,
            est_tokens_saved=0,
            strategy="passthrough",
            condensed=False,
        )

    cleaned = strip_ansi(text)
    cleaned_lines = _collapse_whitespace_and_dedup(cleaned.split("\n"))
    cleaned_body = "\n".join(cleaned_lines)
    cleaned_bytes = len(cleaned_body.encode("utf-8"))
    exceeds_lines = max_lines is not None and max_lines > 0 and len(cleaned_lines) > max_lines

    # Passthrough when already compact and nothing significant changed
    if raw_bytes <= max_bytes and not exceeds_lines and cleaned_bytes >= raw_bytes - 32:
        return CondenseResult(
            text=text,
            raw_bytes=raw_bytes,
            out_bytes=raw_bytes,
            raw_lines=raw_lines,
            out_lines=raw_lines,
            omitted_lines=0,
            est_tokens_saved=0,
            strategy="passthrough",
            condensed=False,
        )

    strategy = "clean"
    omitted = max(0, raw_lines - len(cleaned_lines))
    candidate_lines = cleaned_lines

    if cleaned_bytes > max_bytes:
        json_summary = _try_summarize_json_or_jsonl(cleaned)
        if json_summary is not None:
            candidate_lines, strategy = json_summary
            omitted = max(0, raw_lines - len(candidate_lines))
        else:
            strategy = "head_tail"

    candidate_body = "\n".join(candidate_lines)
    header_reserve = 80
    body_budget = max(128, max_bytes - header_reserve)
    body_line_cap = max(6, max_lines - 1) if (max_lines is not None and max_lines > 0) else None

    if len(candidate_body.encode("utf-8")) > body_budget or (
        body_line_cap is not None and len(candidate_lines) > body_line_cap
    ):
        resolved_kind = (
            kind
            if kind in {"diff", "search", "log", "file"}
            else classify_tool_output(cleaned, command=command)
        )
        if strategy in {"clean", "head_tail"} and resolved_kind in {"log", "file", "search", "diff"}:
            if resolved_kind == "log":
                candidate_body, omitted = filter_log_output(cleaned, body_budget, max_lines=body_line_cap)
                strategy = "log_filter"
            elif resolved_kind == "file":
                candidate_body, omitted = filter_file_output(cleaned, body_budget, max_lines=body_line_cap)
                strategy = "file_outline"
            elif resolved_kind == "search":
                candidate_body, omitted = filter_search_output(cleaned, body_budget, max_lines=body_line_cap)
                strategy = "search_grouped"
            else:
                candidate_body, omitted = filter_diff_output(cleaned, body_budget, max_lines=body_line_cap)
                strategy = "diff_filter"
        else:
            truncated_lines, trunc_omitted = _select_head_signal_tail(
                candidate_lines,
                body_budget,
                max_lines=body_line_cap,
            )
            candidate_body = "\n".join(truncated_lines)
            if strategy in {"clean", "head_tail"}:
                strategy = "head_tail"
                omitted = max(omitted, trunc_omitted)
            else:
                strategy = f"{strategy}+head_tail"
                omitted = max(omitted, trunc_omitted)

    final_text, out_bytes, est_saved = _format_with_header(candidate_body, raw_bytes)
    if out_bytes >= raw_bytes:
        # Never expand output beyond raw input
        return CondenseResult(
            text=text,
            raw_bytes=raw_bytes,
            out_bytes=raw_bytes,
            raw_lines=raw_lines,
            out_lines=raw_lines,
            omitted_lines=0,
            est_tokens_saved=0,
            strategy="passthrough",
            condensed=False,
        )

    out_lines = len(final_text.splitlines())
    return CondenseResult(
        text=final_text,
        raw_bytes=raw_bytes,
        out_bytes=out_bytes,
        raw_lines=raw_lines,
        out_lines=out_lines,
        omitted_lines=omitted,
        est_tokens_saved=est_saved,
        strategy=strategy,
        condensed=True,
    )
