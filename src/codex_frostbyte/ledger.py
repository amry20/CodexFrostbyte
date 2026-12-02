"""JSONL savings ledger for CodexFrostByte."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


def record_saving(
    ledger_path: Path,
    *,
    source: str,
    command: str,
    original_bytes: int,
    condensed_bytes: int,
    session_id: str = "",
    cache_hit: bool = False,
    rewritten: bool | None = None,
    input_items: int | None = None,
    prompt_tokens: int | None = None,
    cached_tokens: int | None = None,
    output_tokens: int | None = None,
    reasoning_tokens: int | None = None,
    model: str | None = None,
    exit_code: int | None = None,
    strategy: str | None = None,
    status: str = "",
    request_id: str = "",
) -> None:
    """Append a single savings or telemetry event to the JSONL ledger."""
    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        saved_bytes = max(0, original_bytes - condensed_bytes)
        entry: dict[str, Any] = {
            "ts": time.time(),
            "source": source,
            "command": command[:200],
            "original_bytes": original_bytes,
            "condensed_bytes": condensed_bytes,
            "saved_bytes": saved_bytes,
            "est_tokens_saved": saved_bytes // 4,
            "session_id": session_id,
            "cache_hit": cache_hit,
        }
        if rewritten is not None:
            entry["rewritten"] = rewritten
        if input_items is not None:
            entry["input_items"] = input_items
        if prompt_tokens is not None:
            entry["prompt_tokens"] = prompt_tokens
        if cached_tokens is not None:
            entry["cached_tokens"] = cached_tokens
        if output_tokens is not None:
            entry["output_tokens"] = output_tokens
        if reasoning_tokens is not None:
            entry["reasoning_tokens"] = reasoning_tokens
        if model is not None:
            entry["model"] = model[:80]
        if exit_code is not None:
            entry["exit_code"] = exit_code
        if strategy is not None:
            entry["strategy"] = strategy[:40]
        if status:
            entry["status"] = status
        if request_id:
            entry["request_id"] = request_id
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def summarize_ledger(ledger_path: Path) -> dict[str, Any]:
    """Return aggregate savings statistics from the JSONL ledger."""
    if not ledger_path.is_file():
        return {"events": 0, "original_bytes": 0, "condensed_bytes": 0, "saved_bytes": 0, "est_tokens_saved": 0}
    events = 0
    orig = 0
    cond = 0
    saved = 0
    try:
        with ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                events += 1
                orig += int(row.get("original_bytes", 0))
                cond += int(row.get("condensed_bytes", 0))
                saved += int(row.get("saved_bytes", 0))
    except OSError:
        pass
    return {
        "events": events,
        "original_bytes": orig,
        "condensed_bytes": cond,
        "saved_bytes": saved,
        "est_tokens_saved": saved // 4,
    }


def mitm_activity_path(ledger_path: Path) -> Path:
    """Return path to the companion MITM activity state JSON file."""
    return ledger_path.parent / "mitm_activity.json"


def read_mitm_activity(ledger_path: Path) -> dict[str, Any]:
    """Read last-seen Codex MITM activity safely, returning defaults if absent/corrupt."""
    defaults: dict[str, Any] = {
        "total_codex_requests": 0,
        "responses_requests": 0,
        "last_seen_ts": None,
        "last_method": "",
        "last_url": "",
    }
    act_path = mitm_activity_path(ledger_path)
    if not act_path.is_file():
        return defaults
    try:
        data = json.loads(act_path.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(data, dict):
            return defaults
        return {
            "total_codex_requests": int(data.get("total_codex_requests") or 0),
            "responses_requests": int(data.get("responses_requests") or 0),
            "last_seen_ts": float(data["last_seen_ts"]) if data.get("last_seen_ts") is not None else None,
            "last_method": str(data.get("last_method") or ""),
            "last_url": str(data.get("last_url") or ""),
        }
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return defaults


def record_mitm_activity(
    ledger_path: Path,
    *,
    method: str,
    url: str,
    is_responses: bool = False,
) -> None:
    """Atomically record a Codex host request in mitm_activity.json without touching ledger.jsonl."""
    act_path = mitm_activity_path(ledger_path)
    clean_url = url.split("?", 1)[0][:180]
    cur = read_mitm_activity(ledger_path)
    updated = {
        "total_codex_requests": int(cur["total_codex_requests"]) + 1,
        "responses_requests": int(cur["responses_requests"]) + (1 if is_responses else 0),
        "last_seen_ts": time.time(),
        "last_method": method.upper()[:12],
        "last_url": clean_url,
    }
    try:
        act_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = act_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, act_path)
    except OSError:
        pass
