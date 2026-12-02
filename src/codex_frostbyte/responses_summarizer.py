"""Deterministic prefix summarizer for OpenAI Responses API (Codex CLI, VS Code, Desktop App).

Rewrites the *old* part of a Responses API `input` history and keeps the rewrite
byte-stable across turns using chain-hashed frozen prefixes so prompt caching
continues to hit.

Protocol safety rules:
- `reasoning`, `function_call`, and `custom_tool_call` items pass through VERBATIM.
- `function_call_output` and `custom_tool_call_output` items keep `type` and `call_id`; only `output` (str or list of text parts) is condensed.
- `message` items above `text_threshold` have their text condensed.
"""

from __future__ import annotations

from collections import Counter, OrderedDict
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from .content_filters import (
    classify_tool_output,
    condense_by_kind,
    extract_command_from_args,
)

DEFAULT_TAIL_KEEP = 6
DEFAULT_MIN_ITEMS = 12
DEFAULT_MIN_CHARS = 16_000
DEFAULT_EXTEND_MIN = 6
DEFAULT_EXTEND_MIN_CHARS = 12_000
DEFAULT_EXTEND_FORCE_CHARS = 24_000
DEFAULT_TEXT_THRESHOLD = 600
DEFAULT_RESPONSE_BUDGET = 400
DEFAULT_DELTA_OUTPUT_THRESHOLD = 3_000
DEFAULT_DELTA_OUTPUT_BUDGET = 2_000
DEFAULT_DELTA_FILE_THRESHOLD = 8_000
DEFAULT_DELTA_FILE_BUDGET = 6_000
DEFAULT_AUTO_COMPACT_MIN_ITEMS = 40
DEFAULT_AUTO_COMPACT_MIN_CHARS = 140_000
DEFAULT_AUTO_COMPACT_TAIL_KEEP = 8
MAX_PREFIX_CACHE_BYTES = 8 * 1024 * 1024
MAX_PERSISTED_PREFIXES = 16

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TEMPLATE_NORM_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
    r"|\b(?:0x)?[0-9a-fA-F]{8,}\b"
    r"|\b\d+(?:\.\d+)?\b"
)
_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_./:-]{1,}")
_ERROR_SIGNAL_RE = re.compile(
    r"(?i)\b(?:error|fail(?:ed|ure)?|exception|traceback|assertionerror|panic|fatal|warn(?:ing)?|exit\s+code\s+[1-9]\d*|errno|denied|timeout|refused)\b"
)
_SUMMARY_SIGNAL_RE = re.compile(
    r"(?i)(?:\b(?:passed|failed|skipped|total|saved|summary|result|commit|diff --git)\b|^@@\s|^(?:def|class|async def)\s|[A-Za-z0-9_./\\-]+\.[a-z]{1,4}:\d+)"
)


def _normalize_template(line: str) -> str:
    s = _TEMPLATE_NORM_RE.sub("<N>", line.strip())
    return _WS_RE.sub(" ", s)


def _tokenize(line: str) -> set[str]:
    return {m.group(0).lower() for m in _WORD_RE.finditer(line)}


def select_key_lines(text: str, budget: int) -> str:
    """Deterministically select high-signal, non-redundant lines within `budget` chars."""
    if budget <= 0:
        return ""
    cleaned = _ANSI_RE.sub("", text).strip()
    if len(cleaned) <= budget:
        return cleaned

    raw_lines = [ln.rstrip() for ln in cleaned.splitlines() if ln.strip()]
    if not raw_lines:
        return cleaned[:budget]

    if len(raw_lines) > 2500:
        raw_lines = raw_lines[:1500] + raw_lines[-1000:]

    tpl_counts: Counter[str] = Counter()
    for ln in raw_lines:
        tpl_counts[_normalize_template(ln)] += 1

    deduped: list[tuple[int, str]] = []
    seen_tpls: set[str] = set()
    for idx, ln in enumerate(raw_lines):
        tpl = _normalize_template(ln)
        if tpl in seen_tpls:
            continue
        seen_tpls.add(tpl)
        cnt = tpl_counts[tpl]
        deduped.append((idx, f"{ln} [x{cnt}]" if cnt > 1 else ln))

    tokens_list = [_tokenize(ln) for _, ln in deduped]
    df: Counter[str] = Counter()
    for toks in tokens_list:
        for tok in toks:
            df[tok] += 1

    n_docs = max(1, len(deduped))
    total_orig = len(raw_lines)
    scored: list[tuple[float, int, str, set[str]]] = []
    for (idx, ln), toks in zip(deduped, tokens_list):
        tfidf = sum(math.log((n_docs + 1) / (df[t] + 1)) + 1.0 for t in toks) / max(1.0, math.sqrt(len(toks)))
        bonus = 0.0
        if _ERROR_SIGNAL_RE.search(ln):
            bonus += 5.0
        if _SUMMARY_SIGNAL_RE.search(ln):
            bonus += 2.5
        if idx < 3 or idx >= total_orig - 3:
            bonus += 1.5
        scored.append((tfidf + bonus, idx, ln, toks))

    scored.sort(key=lambda x: x[0], reverse=True)
    candidates = scored[:120]

    selected: list[tuple[int, str]] = []
    used = 0
    for _, idx, ln, _ in candidates:
        cost = len(ln) + (1 if selected else 0)
        if used + cost <= budget:
            selected.append((idx, ln))
            used += cost

    if not selected:
        return cleaned[: max(1, budget - 3)] + "..."

    selected.sort(key=lambda x: x[0])
    out = "\n".join(ln for _, ln in selected)
    return out[:budget]


def condense_tool_text(
    text: str,
    budget: int,
    *,
    kind: str = "",
    tool_name: str = "",
    command: str = "",
) -> str:
    """Condense tool text using content-aware filters without breaking JSON results."""
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        out, _kind, _omitted = condense_by_kind(
            text, budget, kind=kind, tool_name=tool_name, command=command
        )
        return out
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        out, _kind, _omitted = condense_by_kind(
            text, budget, kind=kind, tool_name=tool_name, command=command
        )
        return out
    if not isinstance(value, (dict, list)):
        out, _kind, _omitted = condense_by_kind(
            text, budget, kind=kind, tool_name=tool_name, command=command
        )
        return out

    fields: list[tuple[dict[str, Any], str, str]] = []
    pending: list[tuple[Any, int]] = [(value, 0)]
    visited = 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if depth > 12 or visited > 4096 or len(fields) > 1024:
            return text
        if isinstance(node, dict):
            for key, child in node.items():
                if key in {"text", "output", "stdout", "stderr", "content", "result", "diff", "body"} and isinstance(child, str):
                    fields.append((node, key, child))
                elif isinstance(child, (dict, list)):
                    pending.append((child, depth + 1))
        elif isinstance(node, list):
            pending.extend((child, depth + 1) for child in node if isinstance(child, (dict, list)))
    if not fields:
        return text

    for node, key, _ in fields:
        node[key] = ""
    base = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    if base >= budget:
        return text
    field_budget = max(1, (budget - base) // len(fields))
    for _ in range(12):
        for node, key, original in fields:
            out, _k, _o = condense_by_kind(
                original, field_budget, kind=kind, tool_name=tool_name, command=command
            )
            node[key] = out
        condensed = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(condensed) <= budget:
            return condensed if len(condensed) < len(text) else text
        if field_budget == 1:
            break
        field_budget = max(1, field_budget // 2)
    return text


class ToolCallTracker:
    """Bounded LRU tracker mapping server-issued call_ids to tool metadata and pending status."""

    def __init__(self, max_entries: int = 1024) -> None:
        self.max_entries = max_entries
        self._meta: OrderedDict[str, tuple[str, str, str]] = OrderedDict()
        self._pending: set[str] = set()

    def record_call(
        self,
        call_id: str,
        name: str = "",
        arguments: Any = "",
        *,
        pending: bool = True,
    ) -> None:
        if not call_id:
            return
        command = extract_command_from_args(name, arguments)
        hint = classify_tool_output("", tool_name=name, command=command) if (name or command) else ""
        if hint == "generic":
            hint = ""
        self._meta[call_id] = (name, command, hint)
        self._meta.move_to_end(call_id)
        if pending:
            self._pending.add(call_id)
        while len(self._meta) > self.max_entries:
            evicted_id, _ = self._meta.popitem(last=False)
            self._pending.discard(evicted_id)

    def record_from_response_event(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        ev_type = payload.get("type")
        if ev_type in {"response.output_item.done", "response.output_item.added"}:
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") in {"function_call", "custom_tool_call"}:
                cid = str(item.get("call_id") or "")
                name = str(item.get("name") or "")
                args = item.get("arguments") if "arguments" in item else item.get("input", "")
                self.record_call(cid, name, args, pending=True)
            return
        if ev_type in {"response.completed", "response.done"} or (
            not ev_type and isinstance(payload.get("output"), list)
        ):
            resp = payload.get("response") if isinstance(payload.get("response"), dict) else payload
            output = resp.get("output") if isinstance(resp, dict) else None
            if isinstance(output, list):
                for item in output:
                    if isinstance(item, dict) and item.get("type") in {"function_call", "custom_tool_call"}:
                        cid = str(item.get("call_id") or "")
                        name = str(item.get("name") or "")
                        args = item.get("arguments") if "arguments" in item else item.get("input", "")
                        self.record_call(cid, name, args, pending=True)

    def record_from_input_items(self, items: list[Any]) -> None:
        for item in items:
            if isinstance(item, dict) and item.get("type") in {"function_call", "custom_tool_call"}:
                cid = str(item.get("call_id") or "")
                name = str(item.get("name") or "")
                args = item.get("arguments") if "arguments" in item else item.get("input", "")
                if cid and cid not in self._meta:
                    self.record_call(cid, name, args, pending=False)

    def lookup(self, call_id: str) -> tuple[str, str, str]:
        return self._meta.get(call_id, ("", "", ""))

    def is_pending(self, call_id: str) -> bool:
        return bool(call_id) and call_id in self._pending

    def mark_output_seen(self, call_id: str) -> None:
        self._pending.discard(call_id)

    def snapshot_metadata(self) -> dict[str, tuple[str, str, str]]:
        return dict(self._meta)


def _item_chars(item: Any) -> int:
    return len(json.dumps(item, ensure_ascii=False, separators=(",", ":")))


def _chain_hashes(items: list[Any]) -> list[str]:
    hashes: list[str] = []
    h = hashlib.sha256()
    for item in items:
        raw = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        h.update(raw)
        hashes.append(h.hexdigest()[:24])
    return hashes


class FrozenPrefixStore:
    """LRU + optional JSON-backed store of frozen rewritten prefixes."""

    def __init__(self, path: Path | None = None, max_entries: int = 256) -> None:
        self.path = path
        self.max_entries = max_entries
        self._entries: OrderedDict[str, list[Any]] = OrderedDict()
        if path is not None:
            try:
                if path.stat().st_size > MAX_PREFIX_CACHE_BYTES:
                    return
                saved = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and saved.get("version") == 1:
                    for key, prefix in saved.get("entries", [])[-max_entries:]:
                        if isinstance(key, str) and isinstance(prefix, list):
                            self._entries[key] = prefix
            except (OSError, ValueError, TypeError):
                pass  # A missing or damaged cache must never block requests.

    def get(self, key: str) -> list[Any] | None:
        val = self._entries.get(key)
        if val is not None:
            self._entries.move_to_end(key)
        return val

    def put(self, key: str, prefix: list[Any]) -> None:
        self._entries[key] = prefix
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        if self.path is None:
            return
        temporary: Path | None = None
        try:
            entries = list(self._entries.items())[-MAX_PERSISTED_PREFIXES:]
            encoded = json.dumps({"version": 1, "entries": entries}, ensure_ascii=False)
            while len(encoded.encode("utf-8")) > MAX_PREFIX_CACHE_BYTES and len(entries) > 1:
                entries.pop(0)
                encoded = json.dumps({"version": 1, "entries": entries}, ensure_ascii=False)
            if len(encoded.encode("utf-8")) > MAX_PREFIX_CACHE_BYTES:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=".frozen-prefix-", dir=self.path.parent)
            temporary = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(encoded)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except OSError:
            pass  # Keep the in-memory prefix if persistence is unavailable.
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


_SCAFFOLDING_PREFIXES = (
    "# agents.md instructions",
    "<instructions>",
    "<environment_context>",
    "<permissions instructions>",
    "<tools>",
)
_KNOWN_CONVERSATION_TYPES = {
    "message",
    "function_call",
    "custom_tool_call",
    "function_call_output",
    "custom_tool_call_output",
    "reasoning",
}


def _is_protected_protocol_item(item: Any) -> bool:
    """Return True for tool schemas, developer/system instructions, compaction tokens, and runtime scaffolding."""
    if not isinstance(item, dict):
        return False
    itype = item.get("type")
    if itype not in _KNOWN_CONVERSATION_TYPES:
        return True
    if item.get("role") in {"system", "developer"}:
        return True
    if itype == "message" and item.get("role") == "user":
        txt = _extract_item_plain_text(item).lstrip().lower()
        if txt.startswith(_SCAFFOLDING_PREFIXES):
            return True
    return False


def _condense_item(
    item: Any,
    *,
    response_budget: int = DEFAULT_RESPONSE_BUDGET,
    text_threshold: int = DEFAULT_TEXT_THRESHOLD,
    kind: str = "",
    tool_name: str = "",
    command: str = "",
) -> Any:
    if not isinstance(item, dict) or _is_protected_protocol_item(item):
        return item
    itype = item.get("type")
    if itype in {"reasoning", "function_call", "custom_tool_call"}:
        return item
    if itype in {"function_call_output", "custom_tool_call_output"}:
        out = item.get("output")
        if isinstance(out, str) and len(out) > response_budget:
            cloned = dict(item)
            cloned["output"] = condense_tool_text(
                out, response_budget, kind=kind, tool_name=tool_name, command=command
            )
            return cloned
        if isinstance(out, list):
            text_parts = [p for p in out if isinstance(p, dict) and isinstance(p.get("text"), str)]
            total_text = sum(len(p["text"]) for p in text_parts)
            if total_text > response_budget and text_parts:
                part_budget = (
                    response_budget
                    if len(text_parts) == 1
                    else max(80, response_budget // len(text_parts))
                )
                new_parts = []
                changed = False
                for p in out:
                    if isinstance(p, dict) and isinstance(p.get("text"), str) and len(p["text"]) > part_budget:
                        cp = dict(p)
                        cp["text"] = condense_tool_text(
                            p["text"], part_budget, kind=kind, tool_name=tool_name, command=command
                        )
                        new_parts.append(cp)
                        changed = True
                    else:
                        new_parts.append(p)
                if changed:
                    cloned = dict(item)
                    cloned["output"] = new_parts
                    return cloned
        return item
    if itype == "message":
        content = item.get("content")
        if isinstance(content, str) and len(content) > text_threshold:
            cloned = dict(item)
            cloned["content"] = select_key_lines(content, text_threshold)
            return cloned
        if isinstance(content, list):
            new_parts = []
            changed = False
            for p in content:
                if isinstance(p, dict) and isinstance(p.get("text"), str) and len(p["text"]) > text_threshold:
                    cp = dict(p)
                    cp["text"] = select_key_lines(p["text"], text_threshold)
                    new_parts.append(cp)
                    changed = True
                else:
                    new_parts.append(p)
            if changed:
                cloned = dict(item)
                cloned["content"] = new_parts
                return cloned
    return item


def summarize_responses_payload(
    payload: dict[str, Any],
    *,
    store: FrozenPrefixStore | None = None,
    tail_keep: int = DEFAULT_TAIL_KEEP,
    min_items: int = DEFAULT_MIN_ITEMS,
    min_chars: int = DEFAULT_MIN_CHARS,
    extend_min: int = DEFAULT_EXTEND_MIN,
    extend_min_chars: int = DEFAULT_EXTEND_MIN_CHARS,
    extend_force_chars: int = DEFAULT_EXTEND_FORCE_CHARS,
    response_budget: int = DEFAULT_RESPONSE_BUDGET,
    text_threshold: int = DEFAULT_TEXT_THRESHOLD,
    tool_outputs_only: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Condense old `input` items in an OpenAI Responses API payload with frozen-prefix stability."""
    items = payload.get("input")
    if not isinstance(items, list) or len(items) < min_items:
        return payload, {"rewritten": False, "saved_chars": 0}

    total_chars = sum(_item_chars(it) for it in items)
    if total_chars < min_chars:
        return payload, {"rewritten": False, "saved_chars": 0}

    target_k = len(items) - tail_keep
    if target_k <= 0:
        return payload, {"rewritten": False, "saved_chars": 0}

    hashes = _chain_hashes(items)
    active_store = store or FrozenPrefixStore()

    best_k = 0
    best_prefix: list[Any] | None = None
    cache_suffix = ":tools" if tool_outputs_only else ":full"
    for k in range(target_k, 0, -1):
        hit = active_store.get(hashes[k - 1] + cache_suffix)
        if hit is not None:
            best_k = k
            best_prefix = hit
            break

    delta_items = target_k - best_k
    delta_chars = sum(_item_chars(it) for it in items[best_k:target_k]) if delta_items > 0 else 0

    should_extend = (
        best_prefix is None
        or delta_chars >= extend_force_chars
        or (delta_items >= extend_min and delta_chars >= extend_min_chars)
    )

    if should_extend:
        new_prefix = [
            _condense_item(it, response_budget=response_budget, text_threshold=text_threshold)
            if not tool_outputs_only or (isinstance(it, dict) and it.get("type") in {"function_call_output", "custom_tool_call_output"})
            else it
            for it in items[:target_k]
        ]
        active_store.put(hashes[target_k - 1] + cache_suffix, new_prefix)
        final_items = new_prefix + items[target_k:]
    else:
        assert best_prefix is not None
        final_items = best_prefix + items[best_k:]

    new_chars = sum(_item_chars(it) for it in final_items)
    saved_chars = max(0, total_chars - new_chars)
    if saved_chars == 0:
        return payload, {"rewritten": False, "saved_chars": 0}

    out_payload = dict(payload)
    out_payload["input"] = final_items
    return out_payload, {
        "rewritten": True,
        "saved_chars": saved_chars,
        "original_chars": total_chars,
        "condensed_chars": new_chars,
        "frozen_k": target_k if should_extend else best_k,
    }


def _extract_inline_call_metadata(items: list[Any]) -> dict[str, tuple[str, str, str]]:
    meta: dict[str, tuple[str, str, str]] = {}
    for item in items:
        if isinstance(item, dict) and item.get("type") in {"function_call", "custom_tool_call"}:
            cid = str(item.get("call_id") or "")
            if not cid:
                continue
            name = str(item.get("name") or "")
            args = item.get("arguments") if "arguments" in item else item.get("input", "")
            command = extract_command_from_args(name, args)
            hint = classify_tool_output("", tool_name=name, command=command) if (name or command) else ""
            if hint == "generic":
                hint = ""
            meta[cid] = (name, command, hint)
    return meta


def _output_text_sample(item: dict[str, Any]) -> tuple[str, int]:
    out = item.get("output")
    if isinstance(out, str):
        return out, len(out)
    if isinstance(out, list):
        parts = [p["text"] for p in out if isinstance(p, dict) and isinstance(p.get("text"), str)]
        joined = "\n".join(parts)
        return joined, sum(len(p) for p in parts)
    return "", 0


def summarize_delta_payload(
    payload: dict[str, Any],
    *,
    output_threshold: int = DEFAULT_DELTA_OUTPUT_THRESHOLD,
    output_budget: int = DEFAULT_DELTA_OUTPUT_BUDGET,
    call_metadata: dict[str, tuple[str, str, str]] | None = None,
    only_call_ids: set[str] | None = None,
    file_threshold: int = DEFAULT_DELTA_FILE_THRESHOLD,
    file_budget: int = DEFAULT_DELTA_FILE_BUDGET,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Condense oversized new tool outputs in `previous_response_id` delta requests."""
    items = payload.get("input")
    if not isinstance(items, list) or not items:
        return payload, {"rewritten": False, "saved_chars": 0}

    merged_meta = _extract_inline_call_metadata(items)
    if call_metadata:
        merged_meta.update(call_metadata)

    new_items: list[Any] = []
    any_changed = False
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in {"function_call_output", "custom_tool_call_output"}:
            new_items.append(item)
            continue
        cid = str(item.get("call_id") or "")
        if only_call_ids is not None and cid not in only_call_ids:
            new_items.append(item)
            continue
        sample, total_len = _output_text_sample(item)
        tool_name, command, hint = merged_meta.get(cid, ("", "", ""))
        resolved_kind = classify_tool_output(sample, tool_name=tool_name, command=command, hint=hint)
        thresh = file_threshold if resolved_kind == "file" else output_threshold
        budget = file_budget if resolved_kind == "file" else output_budget

        if total_len > thresh:
            condensed = _condense_item(
                item,
                response_budget=budget,
                kind=resolved_kind,
                tool_name=tool_name,
                command=command,
            )
            new_items.append(condensed)
            any_changed = any_changed or (condensed is not item)
        else:
            new_items.append(item)

    if not any_changed:
        return payload, {"rewritten": False, "saved_chars": 0}

    orig_chars = sum(_item_chars(it) for it in items)
    new_chars = sum(_item_chars(it) for it in new_items)
    saved_chars = max(0, orig_chars - new_chars)
    if saved_chars == 0:
        return payload, {"rewritten": False, "saved_chars": 0}

    out_payload = dict(payload)
    out_payload["input"] = new_items
    return out_payload, {
        "rewritten": True,
        "saved_chars": saved_chars,
        "original_chars": orig_chars,
        "condensed_chars": new_chars,
    }


def _extract_item_plain_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            p.get("text", "").strip()
            for p in content
            if isinstance(p, dict) and isinstance(p.get("text"), str) and p.get("text", "").strip()
        ]
        return "\n".join(parts).strip()
    return ""


_EDIT_TOOL_NAMES = {
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
    "patch_file",
    "create_file",
}
_FILE_ARG_KEYS = ("path", "file_path", "target_file", "AbsolutePath", "Path", "TargetFile", "file")


def _extract_tool_file_path(args: Any) -> str:
    """Extract a file path from JSON or dict tool arguments when present."""
    parsed: Any = args
    if isinstance(args, str):
        s = args.strip()
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
            except json.JSONDecodeError:
                parsed = None
        else:
            parsed = None
    if isinstance(parsed, dict):
        for key in _FILE_ARG_KEYS:
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:160]
    return ""


def _build_epoch_digest(
    epoch_items: list[Any],
    raw_chars: int,
    max_chars: int = 4_000,
    *,
    pinned_goal: str = "",
) -> str:
    """Build a deterministic compact digest representing folded conversation turns."""
    first_user_goal = pinned_goal.strip()
    user_notes: list[str] = []
    tool_actions: list[str] = []
    modified_files: list[str] = []
    inspected_files: list[str] = []
    error_notes: list[str] = []
    assistant_notes: list[str] = []

    for it in epoch_items:
        if not isinstance(it, dict):
            continue
        itype = it.get("type")
        if itype == "message":
            role = str(it.get("role") or "")
            txt = _extract_item_plain_text(it)
            if not txt:
                continue
            snippet = _WS_RE.sub(" ", txt)[:220]
            if role == "user":
                if snippet.startswith("[FROSTBYTE_AUTO_COMPACT"):
                    user_notes.append(txt[:600])
                else:
                    if not first_user_goal:
                        first_user_goal = snippet
                    if snippet not in user_notes:
                        user_notes.append(snippet)
            elif role == "assistant":
                if snippet not in assistant_notes:
                    assistant_notes.append(snippet)
        elif itype in {"function_call", "custom_tool_call"}:
            name = str(it.get("name") or "")
            args = it.get("arguments") if "arguments" in it else it.get("input", "")
            cmd = extract_command_from_args(name, args)
            action = f"{name}: {cmd}" if cmd and cmd != name else (name or cmd)
            if action and action not in tool_actions:
                tool_actions.append(action[:160])
            fpath = _extract_tool_file_path(args)
            if fpath:
                lower_name = name.lower()
                if lower_name in _EDIT_TOOL_NAMES or "write" in lower_name or "edit" in lower_name or "patch" in lower_name:
                    if fpath not in modified_files:
                        modified_files.append(fpath)
                elif fpath not in inspected_files and fpath not in modified_files:
                    inspected_files.append(fpath)
        elif itype in {"function_call_output", "custom_tool_call_output"}:
            sample, _ = _output_text_sample(it)
            for ln in sample.splitlines():
                if _ERROR_SIGNAL_RE.search(ln):
                    clean_ln = _WS_RE.sub(" ", ln.strip())[:180]
                    if clean_ln and clean_ln not in error_notes:
                        error_notes.append(clean_ln)
                        if len(error_notes) >= 6:
                            break

    sections = [
        f"[FROSTBYTE_AUTO_COMPACT epoch_items={len(epoch_items)} raw_chars={raw_chars}]"
    ]
    if first_user_goal:
        sections.append(f"Primary goal:\n- {first_user_goal}")
    recent_users = [u for u in user_notes[-4:] if u != first_user_goal]
    if recent_users:
        sections.append("User goals:\n" + "\n".join(f"- {u}" for u in recent_users))
    if modified_files:
        sections.append("Modified files:\n" + "\n".join(f"- {f}" for f in modified_files[-12:]))
    if inspected_files:
        sections.append("Inspected files:\n" + "\n".join(f"- {f}" for f in inspected_files[-12:]))
    if tool_actions:
        sections.append("Recent tool actions:\n" + "\n".join(f"- {a}" for a in tool_actions[-10:]))
    if error_notes:
        sections.append("Observed errors:\n" + "\n".join(f"- {e}" for e in error_notes[-5:]))
    if assistant_notes:
        sections.append("Assistant conclusions:\n" + "\n".join(f"- {a}" for a in assistant_notes[-4:]))

    digest = "\n\n".join(sections)
    if len(digest) > max_chars:
        digest = digest[: max_chars - 24].rstrip() + "\n[digest trimmed]"
    return digest


def _safe_split_index(items: list[Any], sys_end: int, raw_split: int) -> int:
    """Adjust split index backward so tool calls/outputs and preceding reasoning are never orphaned."""
    split_k = max(sys_end, min(len(items), raw_split))
    changed = True
    while changed and split_k > sys_end:
        changed = False
        tail_output_cids = {
            str(it.get("call_id") or "")
            for it in items[split_k:]
            if isinstance(it, dict)
            and it.get("type") in {"function_call_output", "custom_tool_call_output"}
            and it.get("call_id")
        }
        if tail_output_cids:
            for idx in range(sys_end, split_k):
                it = items[idx]
                if (
                    isinstance(it, dict)
                    and it.get("type") in {"function_call", "custom_tool_call"}
                    and str(it.get("call_id") or "") in tail_output_cids
                ):
                    split_k = idx
                    changed = True
                    break
        if (
            split_k > sys_end
            and split_k < len(items)
            and isinstance(items[split_k - 1], dict)
            and items[split_k - 1].get("type") == "reasoning"
        ):
            split_k -= 1
            changed = True
    return split_k


def compact_full_history_payload(
    payload: dict[str, Any],
    *,
    store: FrozenPrefixStore | None = None,
    min_items: int = DEFAULT_AUTO_COMPACT_MIN_ITEMS,
    min_chars: int = DEFAULT_AUTO_COMPACT_MIN_CHARS,
    tail_keep: int = DEFAULT_AUTO_COMPACT_TAIL_KEEP,
    delta_threshold: int = DEFAULT_DELTA_OUTPUT_THRESHOLD,
    delta_budget: int = DEFAULT_DELTA_OUTPUT_BUDGET,
    file_threshold: int = DEFAULT_DELTA_FILE_THRESHOLD,
    file_budget: int = DEFAULT_DELTA_FILE_BUDGET,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Preserve prompt cache across turns via content-aware filtering, breaking cache 1x at epoch threshold."""
    items = payload.get("input")
    if not isinstance(items, list) or not items:
        return payload, {"rewritten": False, "saved_chars": 0, "auto_compacted": False}

    total_chars = sum(_item_chars(it) for it in items)
    hashes = _chain_hashes(items)
    active_store = store or FrozenPrefixStore()

    best_k = 0
    best_prefix: list[Any] | None = None
    for k in range(len(items), 0, -1):
        hit = active_store.get(hashes[k - 1] + ":epoch2")
        if hit is not None:
            best_k = k
            best_prefix = hit
            break

    call_meta = _extract_inline_call_metadata(items)

    def _condense_suffix_item(it: Any) -> Any:
        if not isinstance(it, dict) or it.get("type") not in {"function_call_output", "custom_tool_call_output"}:
            return it
        cid = str(it.get("call_id") or "")
        sample, total_len = _output_text_sample(it)
        t_name, cmd, hint = call_meta.get(cid, ("", "", ""))
        resolved = classify_tool_output(sample, tool_name=t_name, command=cmd, hint=hint)
        thresh = file_threshold if resolved == "file" else delta_threshold
        budget = file_budget if resolved == "file" else delta_budget
        if total_len <= thresh:
            return it
        return _condense_item(
            it,
            response_budget=budget,
            kind=resolved,
            tool_name=t_name,
            command=cmd,
        )

    suffix = items[best_k:]
    condensed_suffix = [_condense_suffix_item(it) for it in suffix]
    suffix_chars = sum(_item_chars(it) for it in condensed_suffix)

    # Below epoch threshold: preserve prefix byte-identically for prompt cache hits
    if len(suffix) < min_items and suffix_chars < min_chars:
        final_items = (best_prefix or []) + condensed_suffix
        new_chars = sum(_item_chars(it) for it in final_items)
        saved_chars = max(0, total_chars - new_chars)
        if saved_chars == 0:
            return payload, {"rewritten": False, "saved_chars": 0, "auto_compacted": False}
        out_payload = dict(payload)
        out_payload["input"] = final_items
        return out_payload, {
            "rewritten": True,
            "auto_compacted": False,
            "saved_chars": saved_chars,
            "original_chars": total_chars,
            "condensed_chars": new_chars,
            "frozen_k": best_k,
        }

    # At/above threshold: intentionally break cache 1x and freeze compact epoch prefix
    raw_split = max(0, len(items) - tail_keep)
    split_k = _safe_split_index(items, 0, raw_split)

    protected_items = [it for it in items[:split_k] if _is_protected_protocol_item(it)]
    foldable_items = [it for it in items[:split_k] if not _is_protected_protocol_item(it)]

    if split_k <= best_k or len(foldable_items) < 4:
        final_items = (best_prefix or []) + condensed_suffix
        new_chars = sum(_item_chars(it) for it in final_items)
        saved_chars = max(0, total_chars - new_chars)
        if saved_chars == 0:
            return payload, {"rewritten": False, "saved_chars": 0, "auto_compacted": False}
        out_payload = dict(payload)
        out_payload["input"] = final_items
        return out_payload, {
            "rewritten": True,
            "auto_compacted": False,
            "saved_chars": saved_chars,
            "original_chars": total_chars,
            "condensed_chars": new_chars,
            "frozen_k": best_k,
        }

    if best_prefix is not None:
        prior_digests = [
            it
            for it in best_prefix
            if isinstance(it, dict)
            and it.get("type") == "message"
            and it.get("role") == "user"
            and _extract_item_plain_text(it).startswith("[FROSTBYTE_AUTO_COMPACT")
        ]
        epoch_source = prior_digests + [
            it for it in items[best_k:split_k] if not _is_protected_protocol_item(it)
        ]
    else:
        epoch_source = foldable_items
    epoch_raw_chars = sum(_item_chars(it) for it in epoch_source)
    digest_text = _build_epoch_digest(epoch_source, epoch_raw_chars)
    digest_msg = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": digest_text}],
    }
    new_prefix = protected_items + [digest_msg]
    tail_items = [_condense_suffix_item(it) for it in items[split_k:]]
    final_items = new_prefix + tail_items
    new_chars = sum(_item_chars(it) for it in final_items)
    saved_chars = max(0, total_chars - new_chars)
    if saved_chars == 0:
        return payload, {"rewritten": False, "saved_chars": 0, "auto_compacted": False}

    active_store.put(hashes[split_k - 1] + ":epoch2", new_prefix)

    out_payload = dict(payload)
    out_payload["input"] = final_items
    return out_payload, {
        "rewritten": True,
        "auto_compacted": True,
        "saved_chars": saved_chars,
        "original_chars": total_chars,
        "condensed_chars": new_chars,
        "frozen_k": split_k,
    }


def _tool_action_sig(item: Any) -> str:
    """Return a normalized tool-call signature for continuity tracking."""
    if not isinstance(item, dict) or item.get("type") not in {"function_call", "custom_tool_call"}:
        return ""
    name = str(item.get("name") or "")
    args = item.get("arguments") if "arguments" in item else item.get("input", "")
    cmd = extract_command_from_args(name, args)
    return f"{name}:{cmd}"[:180] if cmd else name


class SessionShadowStore:
    """Track per-session shadow history and token usage to enable automatic session rollover."""

    def __init__(self, max_sessions: int = 64, max_items_per_session: int = 400) -> None:
        self._max_sessions = max_sessions
        self._max_items = max_items_per_session
        self._sessions: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._alias_to_orig: dict[str, str] = {}

    def resolve_orig_session_id(self, session_id: str) -> str:
        sid = session_id or ""
        seen: set[str] = set()
        while sid in self._alias_to_orig and sid not in seen:
            seen.add(sid)
            sid = self._alias_to_orig[sid]
        return sid

    def _ensure(self, session_id: str) -> dict[str, Any]:
        sid = self.resolve_orig_session_id(session_id) or "default"
        entry = self._sessions.get(sid)
        if entry is None:
            entry = {
                "active_session_id": sid,
                "epoch": 0,
                "last_input_tokens": 0,
                "last_cached_tokens": 0,
                "last_usage_at": 0.0,
                "instructions": None,
                "tools": None,
                "history_items": [],
                "history_complete": False,
                "awaiting_response": False,
                "response_observed": False,
                "pinned_goal": "",
                "pending_rollover": None,
                "last_rollover_report": None,
            }
            self._sessions[sid] = entry
            while len(self._sessions) > self._max_sessions:
                evicted_sid, _ = self._sessions.popitem(last=False)
                self._alias_to_orig = {k: v for k, v in self._alias_to_orig.items() if v != evicted_sid}
        else:
            self._sessions.move_to_end(sid)
        return entry

    def active_session_id(self, orig_session_id: str) -> str:
        if not orig_session_id:
            return ""
        resolved = self.resolve_orig_session_id(orig_session_id)
        entry = self._sessions.get(resolved)
        if entry is None:
            return orig_session_id
        return str(entry.get("active_session_id") or resolved)

    def should_preserve_cache(self, session_id: str, token_limit: int, *, max_age: int = 300) -> bool:
        """Defer optional history compaction while recent server usage shows a healthy cache."""
        entry = self._sessions.get(self.resolve_orig_session_id(session_id))
        if not entry or token_limit <= 0:
            return False
        input_tokens = int(entry.get("last_input_tokens") or 0)
        cached_tokens = int(entry.get("last_cached_tokens") or 0)
        age = time.monotonic() - float(entry.get("last_usage_at") or 0)
        return (
            0 <= age <= max_age
            and input_tokens > 0
            and input_tokens < token_limit * 0.8
            and cached_tokens / input_tokens >= 0.9
        )

    def has_complete_history_prefix(self, session_id: str, items: list[Any]) -> bool:
        """Confirm a reset request repeats every observed item since the last fresh request."""
        entry = self._sessions.get(self.resolve_orig_session_id(session_id))
        if not entry or not entry.get("history_complete") or not entry.get("response_observed"):
            return False
        if entry.get("awaiting_response"):
            return False
        history = entry["history_items"]
        return bool(history) and len(items) > len(history) and items[: len(history)] == history

    def record_request(self, orig_session_id: str, payload: dict[str, Any]) -> None:
        if not orig_session_id or not isinstance(payload, dict):
            return
        entry = self._ensure(orig_session_id)
        if payload.get("instructions"):
            entry["instructions"] = payload["instructions"]
        if payload.get("tools"):
            entry["tools"] = payload["tools"]
        items = payload.get("input")
        if not isinstance(items, list):
            return
        copied = [copy.deepcopy(it) for it in items if isinstance(it, dict)]
        if not copied:
            return
        if not entry.get("pinned_goal"):
            for it in copied:
                if it.get("type") == "message" and it.get("role") == "user":
                    txt = _WS_RE.sub(" ", _extract_item_plain_text(it)).strip()
                    if txt and not txt.startswith("[FROSTBYTE_AUTO_COMPACT"):
                        entry["pinned_goal"] = txt[:220]
                        break
        if payload.get("previous_response_id"):
            if entry["awaiting_response"]:
                entry["history_complete"] = False
            entry["history_items"].extend(copied)
        else:
            entry["history_items"] = copied
            entry["history_complete"] = True
            entry["response_observed"] = False
        entry["awaiting_response"] = True
        if len(entry["history_items"]) > self._max_items:
            entry["history_complete"] = False
            entry["history_items"] = entry["history_items"][-self._max_items :]

    def record_response(self, orig_session_id: str, resp_obj: dict[str, Any]) -> None:
        if not orig_session_id or not isinstance(resp_obj, dict):
            return
        entry = self._ensure(orig_session_id)
        pending = entry.get("pending_rollover")
        output_items = resp_obj.get("output")
        if isinstance(output_items, list):
            entry["awaiting_response"] = False
            pre_sigs = pending.get("pre_tool_actions") if isinstance(pending, dict) else None
            for it in output_items:
                if not isinstance(it, dict):
                    continue
                if isinstance(pre_sigs, set) and not pending.get("measured"):
                    sig = _tool_action_sig(it)
                    if sig and sig in pre_sigs:
                        pending["repeated_tool_calls"] = int(pending.get("repeated_tool_calls") or 0) + 1
                if it.get("type") == "reasoning":
                    continue
                entry["history_items"].append(copy.deepcopy(it))
                entry["response_observed"] = True
            if len(entry["history_items"]) > self._max_items:
                entry["history_complete"] = False
                entry["history_items"] = entry["history_items"][-self._max_items :]
        usage = resp_obj.get("usage")
        if isinstance(usage, dict):
            toks = int(usage.get("input_tokens") or 0)
            if toks > 50:
                entry["last_input_tokens"] = toks
                details = usage.get("input_tokens_details")
                entry["last_cached_tokens"] = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
                entry["last_usage_at"] = time.monotonic()
                if isinstance(pending, dict) and not pending.get("measured"):
                    pre_toks = int(pending.get("pre_rollover_input_tokens") or 0)
                    delta = pre_toks - toks
                    savings_pct = round((delta / pre_toks) * 100.0, 1) if pre_toks > 0 else 0.0
                    pending["measured"] = True
                    entry["last_rollover_report"] = {
                        "epoch": int(pending.get("epoch") or 0),
                        "session_id": str(entry.get("active_session_id") or orig_session_id),
                        "pre_rollover_input_tokens": pre_toks,
                        "post_rollover_input_tokens": toks,
                        "token_delta": delta,
                        "token_savings_pct": savings_pct,
                        "repeated_tool_calls": int(pending.get("repeated_tool_calls") or 0),
                    }

    def backfill_context(self, orig_session_id: str, payload: dict[str, Any]) -> None:
        """Populate missing instructions/tools from cached session shadow state."""
        if not orig_session_id or not isinstance(payload, dict):
            return
        resolved = self.resolve_orig_session_id(orig_session_id)
        entry = self._sessions.get(resolved)
        if not isinstance(entry, dict):
            return
        if not payload.get("instructions") and entry.get("instructions"):
            payload["instructions"] = entry["instructions"]
        if not payload.get("tools") and entry.get("tools"):
            payload["tools"] = entry["tools"]

    def pop_rollover_report(self, orig_session_id: str) -> dict[str, Any] | None:
        if not orig_session_id:
            return None
        resolved = self.resolve_orig_session_id(orig_session_id)
        entry = self._sessions.get(resolved)
        if not isinstance(entry, dict):
            return None
        report = entry.get("last_rollover_report")
        if isinstance(report, dict):
            entry["last_rollover_report"] = None
            return dict(report)
        return None

    def should_rollover(
        self,
        orig_session_id: str,
        token_limit: int,
        payload: dict[str, Any] | None = None,
    ) -> bool:
        if not orig_session_id or token_limit <= 0:
            return False
        resolved = self.resolve_orig_session_id(orig_session_id)
        entry = self._sessions.get(resolved)
        if entry is None:
            return False
        if payload and payload.get("previous_response_id"):
            if not payload.get("instructions") and not entry.get("instructions"):
                return False
        return (
            int(entry.get("last_input_tokens") or 0) >= token_limit
            and len(entry.get("history_items") or []) >= 2
        )

    def build_rollover_payload(
        self,
        orig_session_id: str,
        payload: dict[str, Any],
        *,
        tail_keep: int = 4,
    ) -> tuple[dict[str, Any], str, dict[str, Any]]:
        entry = self._ensure(orig_session_id)
        if payload.get("instructions"):
            entry["instructions"] = payload["instructions"]
        if payload.get("tools"):
            entry["tools"] = payload["tools"]

        prior_items: list[dict[str, Any]] = list(entry.get("history_items") or [])
        req_items = payload.get("input")
        req_list = [copy.deepcopy(it) for it in req_items if isinstance(it, dict)] if isinstance(req_items, list) else []

        if payload.get("previous_response_id"):
            combined = prior_items + req_list
        else:
            combined = req_list or prior_items

        raw_split = max(0, len(combined) - max(1, tail_keep) - len(req_list))
        split_k = _safe_split_index(combined, 0, raw_split) if combined else 0
        if split_k == 0 and len(combined) > len(req_list):
            split_k = _safe_split_index(combined, 0, len(combined) - len(req_list))

        protected_items = [it for it in combined[:split_k] if _is_protected_protocol_item(it)]
        foldable_items = [it for it in combined[:split_k] if not _is_protected_protocol_item(it)]
        if not foldable_items:
            return payload, self.active_session_id(orig_session_id) or orig_session_id, {
                "rewritten": False,
                "rolled_over": False,
            }
        tail_items = combined[split_k:]

        orig_sid = self.resolve_orig_session_id(orig_session_id)
        entry = self._ensure(orig_sid)
        epoch_raw_chars = sum(_item_chars(it) for it in foldable_items)
        digest_text = _build_epoch_digest(
            foldable_items,
            epoch_raw_chars,
            pinned_goal=str(entry.get("pinned_goal") or ""),
        )
        digest_msg = {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": digest_text}],
        }
        new_input = protected_items + [digest_msg] + tail_items

        entry["epoch"] = int(entry.get("epoch") or 0) + 1
        new_sid = f"{orig_sid}-fb{entry['epoch']}"
        entry["active_session_id"] = new_sid
        self._alias_to_orig[new_sid] = orig_sid
        prev_tokens = int(entry.get("last_input_tokens") or 0)
        entry["last_input_tokens"] = 0
        entry["history_items"] = [copy.deepcopy(it) for it in new_input]
        pre_sigs = {sig for sig in (_tool_action_sig(it) for it in foldable_items[-40:]) if sig}
        entry["pending_rollover"] = {
            "epoch": entry["epoch"],
            "pre_rollover_input_tokens": prev_tokens,
            "pre_tool_actions": pre_sigs,
            "repeated_tool_calls": 0,
            "measured": False,
        }

        out_payload = dict(payload)
        out_payload.pop("previous_response_id", None)
        out_payload["input"] = new_input
        if not out_payload.get("instructions") and entry.get("instructions"):
            out_payload["instructions"] = entry["instructions"]
        if not out_payload.get("tools") and entry.get("tools"):
            out_payload["tools"] = entry["tools"]
        for key in ("prompt_cache_key", "session_id", "conversation_id"):
            if key in out_payload or key == "prompt_cache_key":
                out_payload[key] = new_sid

        return out_payload, new_sid, {
            "rewritten": True,
            "rolled_over": True,
            "old_session_id": orig_session_id,
            "new_session_id": new_sid,
            "epoch": entry["epoch"],
            "previous_input_tokens": prev_tokens,
            "original_items": len(combined),
            "new_items": len(new_input),
        }
