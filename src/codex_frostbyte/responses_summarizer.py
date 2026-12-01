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
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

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


def condense_tool_text(text: str, budget: int) -> str:
    """Condense tool text without turning a JSON result into a broken fragment."""
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        return select_key_lines(text, budget)
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return select_key_lines(text, budget)
    if not isinstance(value, (dict, list)):
        return select_key_lines(text, budget)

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
            node[key] = select_key_lines(original, field_budget)
        condensed = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(condensed) <= budget:
            return condensed if len(condensed) < len(text) else text
        if field_budget == 1:
            break
        field_budget = max(1, field_budget // 2)
    return text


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


def _condense_item(
    item: Any,
    *,
    response_budget: int = DEFAULT_RESPONSE_BUDGET,
    text_threshold: int = DEFAULT_TEXT_THRESHOLD,
) -> Any:
    if not isinstance(item, dict):
        return item
    itype = item.get("type")
    if itype in {"reasoning", "function_call", "custom_tool_call"}:
        return item
    if itype in {"function_call_output", "custom_tool_call_output"}:
        out = item.get("output")
        if isinstance(out, str) and len(out) > response_budget:
            cloned = dict(item)
            cloned["output"] = condense_tool_text(out, response_budget)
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
                        cp["text"] = condense_tool_text(p["text"], part_budget)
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


def summarize_delta_payload(
    payload: dict[str, Any],
    *,
    output_threshold: int = DEFAULT_DELTA_OUTPUT_THRESHOLD,
    output_budget: int = DEFAULT_DELTA_OUTPUT_BUDGET,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Condense oversized new tool outputs in `previous_response_id` delta requests."""
    items = payload.get("input")
    if not isinstance(items, list) or not items:
        return payload, {"rewritten": False, "saved_chars": 0}

    new_items: list[Any] = []
    any_changed = False
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in {"function_call_output", "custom_tool_call_output"}:
            new_items.append(item)
            continue
        out = item.get("output")
        if isinstance(out, str):
            if len(out) > output_threshold:
                new_items.append(_condense_item(item, response_budget=output_budget))
                any_changed = True
            else:
                new_items.append(item)
        elif isinstance(out, list):
            total_text = sum(
                len(p["text"]) for p in out if isinstance(p, dict) and isinstance(p.get("text"), str)
            )
            if total_text > output_threshold:
                condensed = _condense_item(item, response_budget=output_budget)
                new_items.append(condensed)
                any_changed = any_changed or (condensed is not item)
            else:
                new_items.append(item)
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
