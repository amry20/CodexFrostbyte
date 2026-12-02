"""Content-aware anti-re-read tool output classification and filtering."""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from html.parser import HTMLParser
from typing import Any

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
_SEARCH_LINE_RE = re.compile(r"^([^\s:][^:]*):(\d+):(.*)$")
_NUMBERED_FILE_LINE_RE = re.compile(r"^\s*(\d+)[:|\t ](.*)$")

_TOOL_FILE_NAMES = {
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "open_file",
    "cat",
    "get_file",
}
_TOOL_SEARCH_NAMES = {
    "grep_search",
    "find_by_name",
    "list_dir",
    "ripgrep",
    "search_files",
    "glob",
}
_TOOL_WEB_NAMES = {
    "web_fetch",
    "fetch",
    "fetch_url",
    "read_url_content",
    "web_search",
    "http_get",
    "curl",
    "wget",
}
_CMD_WEB_RE = re.compile(
    r"(?:^|\s|[|;&])(curl|wget|Invoke-WebRequest|Invoke-RestMethod|iwr|irm|http|lynx|w3m)\b",
    re.IGNORECASE,
)
_HTML_DETECT_RE = re.compile(r"^\s*(?:<!doctype\s+html|<html\b|<head\b|<body\b|<div\b|<p\b|<script\b)", re.IGNORECASE)
_TOOL_DIFF_NAMES = {"apply_patch", "edit_file", "write_file"}

_CMD_DIFF_RE = re.compile(r"(?i)(?:^|[;&|]\s*)(?:git\s+(?:diff|show)|apply_patch)\b")
_CMD_SEARCH_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*)(?:rg|grep|ag|ack|fd|find|tree|ls|dir|gci|get-childitem|select-string)\b"
)
_CMD_LOG_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*)(?:pytest|(?:python(?:\d+(?:\.\d+)*)?|py(?:\s+-\d+(?:\.\d+)*)?)\s+-m\s+(?:pytest|unittest)|"
    r"unittest|npm\s+test|pnpm\s+test|yarn\s+test|cargo\s+test|go\s+test|jest|vitest|"
    r"git\s+(?:log|status)|docker\s+logs|kubectl\s+logs|tail)\b"
)
_CMD_FILE_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*)(?:cat|type|head|gc|get-content|bat|nl|sed\s+-n)\b"
)

_LOG_TS_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}|\[\d{2}:\d{2}:\d{2})")
_LOG_LEVEL_RE = re.compile(r"\b(?:INFO|DEBUG|WARN(?:ING)?|ERROR|FATAL|TRACE|CRITICAL)\b")
_TEST_MARKER_RE = re.compile(
    r"(?:Traceback \(most recent call last\):|^=== FAILURES ===|^FAILED\b|\bRan \d+ tests?\b|"
    r"\bAssertionError\b|\b\d+ (?:passed|failed|skipped|errors?)\b)"
)
_LOG_ERROR_RE = re.compile(
    r"(?i)(?:\b(?:error|err|fatal|panic|exception|traceback|failed|failure|assertionerror|"
    r"command\s+failed|segmentation\s+fault|core\s+dumped)\b"
    r"|^\s*(?:E\s+|!+\s|FAIL\b|ERROR\b|FATAL\b|WARN(?:ING)?\b|Caused by:|File \"[^\"]+\", line \d+)"
    r"|\b\d+\s+(?:passed|failed|skipped|errors?|warnings?|xfailed|xpassed)\b)"
)
_TRACEBACK_START_RE = re.compile(r"^\s*Traceback \(most recent call last\):")

_CODE_STRUCTURE_RE = re.compile(
    r"^\s*(?:def\s+\w+|async\s+def\s+\w+|class\s+\w+|import\s+\w+|from\s+[\w.]+\s+import\b|"
    r"function\s+\w+|export\s+(?:default\s+)?(?:function|class|const|interface|type)\b|"
    r"const\s+\w+\s*=|interface\s+\w+|struct\s+\w+|impl\b|fn\s+\w+|func\s+\w+|"
    r"#\s+\S|\[[^\]]+\]\s*$)"
)
_FILE_HEADING_OR_SYMBOL_RE = re.compile(
    r"^\s*(?:\d+[:|\t ]\s*)?(?:def\s+|async\s+def\s+|class\s+|function\s+|"
    r"export\s+|interface\s+|type\s+|struct\s+|fn\s+|impl\s+|func\s+|#\s+|\[[^\]]+\]\s*$)"
)

_TEMPLATE_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_TEMPLATE_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
    r"|\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"
)
_TEMPLATE_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_TEMPLATE_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


def extract_command_from_args(tool_name: str, args_raw: Any) -> str:
    """Extract command or file-path text from tool arguments (dict or JSON string)."""
    if isinstance(args_raw, dict):
        parsed = args_raw
    elif isinstance(args_raw, str):
        raw = args_raw.strip()
        if not raw:
            return ""
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
                parsed = obj if isinstance(obj, dict) else {}
            except json.JSONDecodeError:
                return raw[:240]
        else:
            return raw[:240]
    else:
        return ""

    for key in ("command", "cmd", "input", "path", "file_path", "TargetFile", "SearchPath", "DirectoryPath"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:240]
    if tool_name:
        return tool_name
    return ""


def _is_json_text(text: str) -> bool:
    s = text.strip()
    if not s:
        return False
    if (s[0] == "{" and s[-1] == "}") or (s[0] == "[" and s[-1] == "]"):
        try:
            obj = json.loads(s)
            return isinstance(obj, (dict, list))
        except json.JSONDecodeError:
            pass
    lines = [ln.strip() for ln in s.splitlines()[:20] if ln.strip()]
    if len(lines) >= 6:
        ok = 0
        for ln in lines:
            if ln.startswith("{") and ln.endswith("}"):
                try:
                    if isinstance(json.loads(ln), dict):
                        ok += 1
                except json.JSONDecodeError:
                    pass
        if ok >= 6 and ok >= len(lines) * 0.7:
            return True
    return False


def classify_tool_output(
    text: str,
    *,
    tool_name: str = "",
    command: str = "",
    hint: str = "",
) -> str:
    """Classify tool output into diff, search, log, file, json, web, or generic."""
    if hint in {"diff", "search", "log", "file", "json", "web"}:
        return hint

    t_low = (tool_name or "").strip().lower()
    cmd = (command or "").strip()

    if t_low in _TOOL_DIFF_NAMES or (cmd and _CMD_DIFF_RE.search(cmd)):
        return "diff"
    if t_low in _TOOL_FILE_NAMES or (cmd and _CMD_FILE_RE.search(cmd)):
        return "file"
    if t_low in _TOOL_SEARCH_NAMES or (cmd and _CMD_SEARCH_RE.search(cmd)):
        return "search"
    if t_low in _TOOL_WEB_NAMES or (cmd and _CMD_WEB_RE.search(cmd)):
        return "web"
    if cmd and _CMD_LOG_RE.search(cmd):
        return "log"

    cleaned = _ANSI_RE.sub("", text or "")
    lines = [ln for ln in cleaned.splitlines()[:40] if ln.strip()]
    if not lines:
        return "generic"

    if _HTML_DETECT_RE.match(cleaned):
        return "web"

    if any(ln.startswith("diff --git ") or ln.startswith("*** Begin Patch") for ln in lines):
        return "diff"
    has_minus = any(ln.startswith("--- ") for ln in lines)
    has_plus = any(ln.startswith("+++ ") for ln in lines)
    has_hunk = any(ln.startswith("@@ ") for ln in lines)
    if has_minus and has_plus and has_hunk:
        return "diff"

    if _is_json_text(cleaned):
        return "json"

    sample = lines[:25]
    search_hits = sum(1 for ln in sample if _SEARCH_LINE_RE.match(ln))
    if search_hits >= max(3, int(len(sample) * 0.6)):
        return "search"

    ts_hits = sum(1 for ln in sample if _LOG_TS_RE.match(ln))
    lvl_hits = sum(1 for ln in sample if _LOG_LEVEL_RE.search(ln))
    test_hits = sum(1 for ln in sample if _TEST_MARKER_RE.search(ln))
    if test_hits >= 1 or ts_hits >= max(2, int(len(sample) * 0.25)) or lvl_hits >= max(2, int(len(sample) * 0.25)):
        return "log"

    numbered_hits = sum(1 for ln in sample if _NUMBERED_FILE_LINE_RE.match(ln))
    code_hits = sum(1 for ln in sample if _CODE_STRUCTURE_RE.match(ln))
    if numbered_hits >= max(3, int(len(sample) * 0.6)) or (code_hits >= 3 and ts_hits == 0 and lvl_hits == 0):
        return "file"

    return "generic"


def _clamp_rendered(lines: list[str], budget_chars: int, max_lines: int | None) -> tuple[str, int]:
    """Clamp already-filtered lines strictly within budget_chars (and UTF-8 bytes) and max_lines."""
    extra_omitted = 0
    if max_lines is not None and max_lines > 0 and len(lines) > max_lines:
        keep_head = max(2, max_lines // 3)
        keep_tail = max(2, max_lines - keep_head - 1)
        if keep_head + keep_tail + 1 > max_lines:
            keep_tail = max(1, max_lines - keep_head - 1)
        dropped = len(lines) - keep_head - keep_tail
        extra_omitted += max(0, dropped)
        lines = lines[:keep_head] + [f"… {dropped} lines omitted …"] + (lines[-keep_tail:] if keep_tail else [])

    text = "\n".join(lines)
    if len(text) <= budget_chars and len(text.encode("utf-8")) <= budget_chars:
        return text, extra_omitted

    # Hard byte/char clamp keeping head + tail indicator if needed
    kept: list[str] = []
    used = 0
    for ln in lines:
        add = len((ln + "\n").encode("utf-8"))
        if used + add > budget_chars or len("\n".join(kept + [ln])) > budget_chars:
            rem = budget_chars - used - 4
            if rem >= 16:
                clipped = ln.encode("utf-8")[:rem].decode("utf-8", errors="ignore").rstrip()
                if clipped:
                    kept.append(clipped + "…")
            extra_omitted += max(0, len(lines) - len(kept))
            break
        kept.append(ln)
        used += add
    result = "\n".join(kept)
    if len(result) > budget_chars:
        result = result[: max(1, budget_chars - 1)] + "…"
    return result, extra_omitted


def _normalize_log_template(line: str) -> str:
    s = _TEMPLATE_UUID_RE.sub("<UUID>", line)
    s = _TEMPLATE_TS_RE.sub("<TS>", s)
    s = _TEMPLATE_HEX_RE.sub("<HEX>", s)
    s = _TEMPLATE_NUM_RE.sub("<N>", s)
    return re.sub(r"\s+", " ", s.strip())


def filter_log_output(
    text: str,
    budget_chars: int,
    *,
    max_lines: int | None = None,
    context_radius: int = 2,
) -> tuple[str, int]:
    """Deduplicate repetitive log lines while preserving errors/tracebacks with ±N context lines."""
    cleaned = _ANSI_RE.sub("", text or "")
    lines = [ln.rstrip() for ln in cleaned.splitlines()]
    n = len(lines)
    if n == 0:
        return "", 0
    if len("\n".join(lines)) <= budget_chars and (max_lines is None or n <= max_lines):
        return "\n".join(lines), 0

    protected: set[int] = set()
    error_indices: list[int] = []
    i = 0
    while i < n:
        if _TRACEBACK_START_RE.match(lines[i]):
            start = max(0, i - 1)
            end = min(n, i + 12)
            # Extend until an exception-like line or blank line after frames
            for j in range(i + 1, min(n, i + 20)):
                if not lines[j].startswith(" ") and not lines[j].startswith("\t") and lines[j].strip():
                    end = j + 1
                    break
            for idx in range(start, end):
                protected.add(idx)
            error_indices.append(i)
            i = end
            continue
        if _LOG_ERROR_RE.search(lines[i]):
            error_indices.append(i)
            for idx in range(max(0, i - context_radius), min(n, i + context_radius + 1)):
                protected.add(idx)
        i += 1

    head_count = min(4, n)
    tail_count = min(8, n)
    head_indices = set(range(0, head_count))
    tail_indices = set(range(max(0, n - tail_count), n))

    # Build filtered stream: protect head, tail, and error+context; template-dedup middle noise
    out_items: list[tuple[int, str, int]] = []  # (orig_idx, line, priority: 3=error, 2=tail, 1=head, 0=dedup)
    seen_templates: dict[str, int] = {}
    template_first_pos: dict[str, int] = {}

    for idx, line in enumerate(lines):
        if idx in protected:
            out_items.append((idx, line, 3))
        elif idx in tail_indices:
            out_items.append((idx, line, 2))
        elif idx in head_indices:
            out_items.append((idx, line, 1))
        else:
            if not line.strip():
                continue
            tmpl = _normalize_log_template(line)
            if tmpl in seen_templates:
                seen_templates[tmpl] += 1
            else:
                seen_templates[tmpl] = 1
                template_first_pos[tmpl] = len(out_items)
                out_items.append((idx, line, 0))

    # Annotate repeated template occurrences with [xN]
    for tmpl, count in seen_templates.items():
        if count > 1:
            pos = template_first_pos[tmpl]
            idx, line, prio = out_items[pos]
            out_items[pos] = (idx, f"{line} [x{count}]", prio)

    def _render(items: list[tuple[int, str, int]]) -> tuple[list[str], int]:
        rendered: list[str] = []
        omitted = 0
        prev_idx = -1
        for orig_idx, text_line, _prio in items:
            if prev_idx != -1 and orig_idx > prev_idx + 1:
                gap = orig_idx - prev_idx - 1
                omitted += gap
                rendered.append(f"… {gap} log lines omitted …")
            rendered.append(text_line)
            prev_idx = orig_idx
        if prev_idx != -1 and prev_idx < n - 1:
            gap = n - 1 - prev_idx
            omitted += gap
            rendered.append(f"… {gap} log lines omitted …")
        return rendered, omitted

    cur = list(out_items)
    rendered, omitted = _render(cur)

    def _over(r_lines: list[str]) -> bool:
        body = "\n".join(r_lines)
        if len(body) > budget_chars or len(body.encode("utf-8")) > budget_chars:
            return True
        if max_lines is not None and max_lines > 0 and len(r_lines) > max_lines:
            return True
        return False

    # Drop priority 0 (middle deduped noise), then priority 1 (head), then earliest priority 3 (oldest errors)
    for drop_prio in (0, 1, 3):
        if not _over(rendered):
            break
        while _over(rendered):
            drop_at = next((pos for pos, it in enumerate(cur) if it[2] == drop_prio), None)
            if drop_at is None:
                break
            cur.pop(drop_at)
            rendered, omitted = _render(cur)

    final_text, extra = _clamp_rendered(rendered, budget_chars, max_lines)
    return final_text, omitted + extra


def filter_file_output(
    text: str,
    budget_chars: int,
    *,
    max_lines: int | None = None,
) -> tuple[str, int]:
    """Preserve file order, imports, symbols, and explicit omitted line-range markers (never template-dedup)."""
    cleaned = _ANSI_RE.sub("", text or "")
    lines = cleaned.splitlines()
    n = len(lines)
    if n == 0:
        return "", 0
    if len("\n".join(lines)) <= budget_chars and (max_lines is None or n <= max_lines):
        return "\n".join(lines), 0

    # Parse explicit line numbers if the tool output already numbered lines
    line_nums: list[int] = []
    numbered_matches = 0
    for idx, ln in enumerate(lines, start=1):
        m = _NUMBERED_FILE_LINE_RE.match(ln)
        if m:
            numbered_matches += 1
            line_nums.append(int(m.group(1)))
        else:
            line_nums.append(idx)
    if numbered_matches < max(3, int(n * 0.5)):
        line_nums = list(range(1, n + 1))

    head_keep = min(n, 16)
    tail_keep = min(n, 12)
    selected: set[int] = set(range(0, head_keep))
    selected.update(range(max(0, n - tail_keep), n))

    symbol_indices: list[int] = []
    for idx in range(head_keep, max(head_keep, n - tail_keep)):
        if _FILE_HEADING_OR_SYMBOL_RE.match(lines[idx]):
            selected.add(idx)
            symbol_indices.append(idx)

    def _render(sel: set[int]) -> tuple[list[str], int]:
        sorted_idx = sorted(sel)
        rendered: list[str] = []
        omitted = 0
        prev = -1
        for idx in sorted_idx:
            if idx > prev + 1:
                start_ln = line_nums[prev + 1]
                end_ln = line_nums[idx - 1]
                gap = idx - prev - 1
                omitted += gap
                rendered.append(
                    f"… [lines {start_ln}-{end_ln} omitted ({gap} lines); read specific line range if needed] …"
                )
            rendered.append(lines[idx])
            prev = idx
        if prev < n - 1:
            start_ln = line_nums[prev + 1]
            end_ln = line_nums[-1]
            gap = n - 1 - prev
            omitted += gap
            rendered.append(
                f"… [lines {start_ln}-{end_ln} omitted ({gap} lines); read specific line range if needed] …"
            )
        return rendered, omitted

    rendered, omitted = _render(selected)

    def _over(r_lines: list[str]) -> bool:
        body = "\n".join(r_lines)
        if len(body) > budget_chars or len(body.encode("utf-8")) > budget_chars:
            return True
        if max_lines is not None and max_lines > 0 and len(r_lines) > max_lines:
            return True
        return False

    # Shrink head/tail while keeping >=4 head and >=4 tail, then thin middle symbols if still oversized
    head_list = list(range(0, head_keep))
    tail_list = list(range(max(0, n - tail_keep), n))
    sym_set = set(symbol_indices)
    while _over(rendered) and (len(head_list) > 4 or len(tail_list) > 4):
        if len(head_list) > 4:
            r = head_list.pop()
            if r not in sym_set and r not in tail_list:
                selected.discard(r)
        if len(tail_list) > 4:
            r = tail_list.pop(0)
            if r not in sym_set and r not in head_list:
                selected.discard(r)
        rendered, omitted = _render(selected)

    if _over(rendered) and symbol_indices:
        for idx in reversed(symbol_indices):
            selected.discard(idx)
            rendered, omitted = _render(selected)
            if not _over(rendered):
                break

    final_text, extra = _clamp_rendered(rendered, budget_chars, max_lines)
    return final_text, omitted + extra


def filter_search_output(
    text: str,
    budget_chars: int,
    *,
    max_lines: int | None = None,
    max_per_file: int = 5,
) -> tuple[str, int]:
    """Group search matches by file path and cap per-file hits to preserve multi-file breadth."""
    cleaned = _ANSI_RE.sub("", text or "")
    lines = [ln.rstrip() for ln in cleaned.splitlines() if ln.strip()]
    n = len(lines)
    if n == 0:
        return "", 0
    if len("\n".join(lines)) <= budget_chars and (max_lines is None or n <= max_lines):
        return "\n".join(lines), 0

    grouped: OrderedDict[str, list[str]] = OrderedDict()
    other_lines: list[str] = []
    for ln in lines:
        m = _SEARCH_LINE_RE.match(ln)
        if m:
            path = m.group(1)
            grouped.setdefault(path, []).append(ln)
        else:
            other_lines.append(ln)

    if not grouped:
        # Plain file listing (ls/fd/tree): keep head + tail
        keep_head = max(4, min(20, (max_lines or 40) // 2))
        keep_tail = max(4, min(15, (max_lines or 40) // 3))
        if n <= keep_head + keep_tail:
            return _clamp_rendered(lines, budget_chars, max_lines)
        omitted = n - keep_head - keep_tail
        rendered = lines[:keep_head] + [f"… {omitted} entries omitted …"] + lines[-keep_tail:]
        final_text, extra = _clamp_rendered(rendered, budget_chars, max_lines)
        return final_text, omitted + extra

    total_matches = sum(len(v) for v in grouped.values())
    total_files = len(grouped)
    cap = max_per_file

    def _build(per_file_cap: int) -> tuple[list[str], int]:
        out: list[str] = [f"[search: {total_matches} matches across {total_files} files]"]
        omitted = 0
        for path, hits in grouped.items():
            shown = hits[:per_file_cap]
            out.extend(shown)
            if len(hits) > per_file_cap:
                more = len(hits) - per_file_cap
                omitted += more
                out.append(f"  … (+{more} more matches in {path})")
        out.extend(other_lines[:4])
        return out, omitted

    rendered, omitted = _build(cap)
    while cap > 1 and (
        len("\n".join(rendered)) > budget_chars
        or len("\n".join(rendered).encode("utf-8")) > budget_chars
        or (max_lines is not None and max_lines > 0 and len(rendered) > max_lines)
    ):
        cap -= 1
        rendered, omitted = _build(cap)

    final_text, extra = _clamp_rendered(rendered, budget_chars, max_lines)
    return final_text, omitted + extra


def filter_diff_output(
    text: str,
    budget_chars: int,
    *,
    max_lines: int | None = None,
) -> tuple[str, int]:
    """Preserve diff headers, hunk headers, and +/- lines while trimming long unchanged context."""
    cleaned = _ANSI_RE.sub("", text or "")
    lines = cleaned.splitlines()
    n = len(lines)
    if n == 0:
        return "", 0
    if len("\n".join(lines)) <= budget_chars and (max_lines is None or n <= max_lines):
        return "\n".join(lines), 0

    def _is_diff_signal(ln: str) -> bool:
        return (
            ln.startswith("diff --git ")
            or ln.startswith("index ")
            or ln.startswith("--- ")
            or ln.startswith("+++ ")
            or ln.startswith("@@ ")
            or ln.startswith("*** ")
            or ln.startswith("+")
            or ln.startswith("-")
        )

    keep_indices: set[int] = set()
    for idx, ln in enumerate(lines):
        if _is_diff_signal(ln):
            keep_indices.add(idx)
            if ln.startswith("+") or ln.startswith("-"):
                if idx - 1 >= 0 and lines[idx - 1].startswith(" "):
                    keep_indices.add(idx - 1)
                if idx + 1 < n and lines[idx + 1].startswith(" "):
                    keep_indices.add(idx + 1)

    rendered: list[str] = []
    omitted = 0
    prev = -1
    for idx in sorted(keep_indices):
        if idx > prev + 1:
            gap = idx - prev - 1
            omitted += gap
            rendered.append(f"… {gap} context lines omitted …")
        rendered.append(lines[idx])
        prev = idx
    if prev < n - 1:
        gap = n - 1 - prev
        omitted += gap
        rendered.append(f"… {gap} context lines omitted …")

    body = "\n".join(rendered)
    over_lines = max_lines is not None and max_lines > 0 and len(rendered) > max_lines
    if len(body) <= budget_chars and len(body.encode("utf-8")) <= budget_chars and not over_lines:
        return body, omitted

    # Step 2: drop ±1 unchanged context lines while keeping headers, hunks, and +/- changes
    no_ctx_indices = [idx for idx, ln in enumerate(lines) if _is_diff_signal(ln)]
    no_ctx_rendered: list[str] = []
    no_ctx_omitted = max(0, n - len(no_ctx_indices))
    prev = -1
    for idx in no_ctx_indices:
        if idx > prev + 1:
            no_ctx_rendered.append(f"… {idx - prev - 1} context lines omitted …")
        no_ctx_rendered.append(lines[idx])
        prev = idx
    if prev < n - 1:
        no_ctx_rendered.append(f"… {n - 1 - prev} context lines omitted …")

    no_ctx_body = "\n".join(no_ctx_rendered)
    no_ctx_over_lines = max_lines is not None and max_lines > 0 and len(no_ctx_rendered) > max_lines
    if (
        no_ctx_rendered
        and len(no_ctx_body) <= budget_chars
        and len(no_ctx_body.encode("utf-8")) <= budget_chars
        and not no_ctx_over_lines
    ):
        return no_ctx_body, no_ctx_omitted

    file_count = sum(
        1
        for ln in lines
        if ln.startswith("diff --git ") or ln.startswith("*** Update File:") or ln.startswith("*** Add File:")
    )
    if no_ctx_rendered and file_count <= 4:
        final_text, extra = _clamp_rendered(no_ctx_rendered, budget_chars, max_lines)
        return final_text, no_ctx_omitted + extra

    # Fallback for huge multi-file diffs: per-file summary with headers, hunks, and +/- counts
    summary_lines: list[str] = []
    cur_file = ""
    adds = dels = 0
    for ln in lines:
        if ln.startswith("diff --git ") or ln.startswith("*** Update File:") or ln.startswith("*** Add File:"):
            if cur_file:
                summary_lines.append(f"  (+{adds}/-{dels} lines)")
            cur_file = ln
            adds = dels = 0
            summary_lines.append(ln)
        elif ln.startswith("@@ "):
            summary_lines.append(ln)
        elif ln.startswith("+") and not ln.startswith("+++ "):
            adds += 1
        elif ln.startswith("-") and not ln.startswith("--- "):
            dels += 1
    if cur_file:
        summary_lines.append(f"  (+{adds}/-{dels} lines)")

    if summary_lines:
        omitted = max(omitted, n - len(summary_lines))
        final_text, extra = _clamp_rendered(summary_lines, budget_chars, max_lines)
        return final_text, omitted + extra

    final_text, extra = _clamp_rendered(rendered, budget_chars, max_lines)
    return final_text, omitted + extra


class _HTMLTextExtractor(HTMLParser):
    """Zero-dependency HTML-to-text extractor that drops scripts/styles and preserves block breaks."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "template"}
    _BLOCK_TAGS = {
        "p", "div", "section", "article", "header", "footer", "nav", "aside", "main",
        "li", "tr", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote",
        "dt", "dd", "title",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        out_lines: list[str] = []
        blank_run = 0
        for ln in raw.splitlines():
            collapsed = re.sub(r"[ \t\r\f\v]+", " ", ln).strip()
            if not collapsed:
                blank_run += 1
                if blank_run <= 1 and out_lines:
                    out_lines.append("")
                continue
            blank_run = 0
            out_lines.append(collapsed)
        return "\n".join(out_lines).strip()


def filter_web_output(
    text: str,
    budget_chars: int,
    *,
    max_lines: int | None = None,
) -> tuple[str, int]:
    """Strip HTML tags/scripts/styles from web fetch outputs and clamp to budget."""
    cleaned = _ANSI_RE.sub("", text or "")
    stripped = cleaned.lstrip()
    is_html = bool(_HTML_DETECT_RE.match(stripped)) or ("</html" in cleaned.lower() or "</body" in cleaned.lower())
    if is_html:
        parser = _HTMLTextExtractor()
        try:
            parser.feed(cleaned)
            parser.close()
            extracted = parser.get_text()
        except Exception:
            extracted = re.sub(r"<[^>]+>", " ", cleaned)
            extracted = re.sub(r"[ \t]+", " ", extracted)
        lines = [ln for ln in extracted.splitlines() if ln.strip()]
    else:
        lines = [ln.rstrip() for ln in cleaned.splitlines() if ln.strip()]

    n = len(lines)
    if n == 0:
        return "", 0
    if len("\n".join(lines)) <= budget_chars and (max_lines is None or n <= max_lines):
        return "\n".join(lines), 0

    final_text, extra = _clamp_rendered(lines, budget_chars, max_lines)
    return final_text, extra


def condense_by_kind(
    text: str,
    budget_chars: int,
    *,
    kind: str = "",
    tool_name: str = "",
    command: str = "",
    max_lines: int | None = None,
) -> tuple[str, str, int]:
    """Dispatch text to a content-aware filter; returns (condensed_text, resolved_kind, omitted_lines)."""
    resolved = classify_tool_output(text, tool_name=tool_name, command=command, hint=kind)
    if resolved == "log":
        out, omitted = filter_log_output(text, budget_chars, max_lines=max_lines)
        return out, resolved, omitted
    if resolved == "file":
        out, omitted = filter_file_output(text, budget_chars, max_lines=max_lines)
        return out, resolved, omitted
    if resolved == "search":
        out, omitted = filter_search_output(text, budget_chars, max_lines=max_lines)
        return out, resolved, omitted
    if resolved == "diff":
        out, omitted = filter_diff_output(text, budget_chars, max_lines=max_lines)
        return out, resolved, omitted
    if resolved == "web":
        out, omitted = filter_web_output(text, budget_chars, max_lines=max_lines)
        return out, resolved, omitted

    # Generic fallback: head + signal + tail with explicit gap count
    cleaned = _ANSI_RE.sub("", text or "")
    lines = cleaned.splitlines()
    n = len(lines)
    if n == 0:
        return "", resolved, 0
    if len("\n".join(lines)) <= budget_chars and (max_lines is None or n <= max_lines):
        return "\n".join(lines), resolved, 0

    head_n = min(n, 8)
    tail_n = min(n, 8)
    sel: set[int] = set(range(0, head_n))
    sel.update(range(max(0, n - tail_n), n))
    for idx in range(head_n, max(head_n, n - tail_n)):
        if _LOG_ERROR_RE.search(lines[idx]):
            sel.add(idx)
            if len(sel) >= 36:
                break
    rendered: list[str] = []
    omitted = 0
    prev = -1
    for idx in sorted(sel):
        if prev != -1 and idx > prev + 1:
            gap = idx - prev - 1
            omitted += gap
            rendered.append(f"… {gap} lines omitted …")
        rendered.append(lines[idx])
        prev = idx
    final_text, extra = _clamp_rendered(rendered, budget_chars, max_lines)
    return final_text, resolved, omitted + extra
