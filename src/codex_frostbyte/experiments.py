"""Controlled A/B measurement store for CodexFrostByte baseline vs treatment runs."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .handoff import find_latest_session, read_session_telemetry


def experiments_path(ledger_path: Path) -> Path:
    """Return path to the companion A/B experiments JSON file."""
    return ledger_path.parent / "experiments.json"


def load_experiments(path: Path) -> list[dict[str, Any]]:
    """Load recorded experiment runs safely."""
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [row for row in data if isinstance(row, dict)]


def _save_experiments(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _session_ledger_metrics(ledger_path: Path, session_id: str) -> dict[str, Any]:
    """Aggregate ledger savings and MITM telemetry for a specific session_id."""
    metrics = {
        "events": 0,
        "saved_bytes": 0,
        "est_tokens_saved": 0,
        "mitm_requests": 0,
        "rewritten_requests": 0,
        "ledger_quota_start": None,
        "ledger_quota_end": None,
    }
    if not session_id or not ledger_path.is_file():
        return metrics

    q_values: list[float] = []
    try:
        with ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("session_id") != session_id:
                    continue
                metrics["events"] += 1
                saved = int(row.get("saved_bytes") or 0)
                metrics["saved_bytes"] += saved
                metrics["est_tokens_saved"] += int(row.get("est_tokens_saved") or (saved // 4))
                src = str(row.get("source") or "")
                if src.startswith("mitm"):
                    metrics["mitm_requests"] += 1
                if row.get("rewritten") is True:
                    metrics["rewritten_requests"] += 1
                if row.get("quota_used_percent") is not None:
                    try:
                        q_values.append(float(row["quota_used_percent"]))
                    except (TypeError, ValueError):
                        pass
    except OSError:
        return metrics

    if q_values:
        metrics["ledger_quota_start"] = q_values[0]
        metrics["ledger_quota_end"] = q_values[-1]
    return metrics


def record_experiment(
    ledger_path: Path,
    *,
    label: str,
    task_id: str = "",
    session_id: str = "",
    session_path: Path | None = None,
    sessions_root: Path | None = None,
    quota_delta_percent: float | None = None,
    notes: str = "",
    exp_path: Path | None = None,
) -> dict[str, Any]:
    """Snapshot a Codex session + FrostByte ledger metrics as an A/B experiment run."""
    normalized_label = label.strip().lower() or "treatment"
    target_path = exp_path or experiments_path(ledger_path)
    requested_sid = session_id.strip()
    if session_path is not None:
        if not session_path.is_file():
            raise FileNotFoundError(f"Codex session file not found: {session_path}")
        target_session = session_path
    else:
        target_session = find_latest_session(
            sessions_root=sessions_root,
            session_id=requested_sid or None,
        )
        if target_session is None or not target_session.is_file():
            if requested_sid:
                raise FileNotFoundError(f"Codex session not found: {requested_sid}")
            raise FileNotFoundError("No Codex session rollout JSONL found.")

    telemetry = read_session_telemetry(target_session)
    resolved_session_id = requested_sid or str(telemetry.get("session_id") or "")

    usage = telemetry.get("total_token_usage") or {}
    in_tok = int(usage.get("input_tokens") or 0)
    cached_tok = int(usage.get("cached_input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    reasoning_tok = int(usage.get("reasoning_output_tokens") or 0)
    total_tok = int(usage.get("total_tokens") or (in_tok + out_tok))
    uncached_tok = max(0, in_tok - cached_tok)
    cache_rate = round((cached_tok / in_tok) * 100.0, 2) if in_tok > 0 else 0.0

    rl = telemetry.get("rate_limits") or {}
    primary_rl = rl.get("primary") if isinstance(rl, dict) else {}
    secondary_rl = rl.get("secondary") if isinstance(rl, dict) else {}
    quota_primary = primary_rl.get("used_percent") if isinstance(primary_rl, dict) else None
    quota_secondary = secondary_rl.get("used_percent") if isinstance(secondary_rl, dict) else None

    ledger_metrics = _session_ledger_metrics(ledger_path, resolved_session_id)
    inferred_delta = quota_delta_percent
    if (
        inferred_delta is None
        and ledger_metrics["ledger_quota_start"] is not None
        and ledger_metrics["ledger_quota_end"] is not None
    ):
        inferred_delta = round(
            float(ledger_metrics["ledger_quota_end"]) - float(ledger_metrics["ledger_quota_start"]),
            2,
        )

    now = time.time()
    entry: dict[str, Any] = {
        "run_id": f"{normalized_label}-{int(now * 1000)}",
        "ts": now,
        "label": normalized_label,
        "task_id": task_id.strip(),
        "session_id": resolved_session_id,
        "session_path": str(target_session) if target_session else "",
        "notes": notes.strip(),
        "input_tokens": in_tok,
        "cached_input_tokens": cached_tok,
        "uncached_input_tokens": uncached_tok,
        "cache_hit_percent": cache_rate,
        "output_tokens": out_tok,
        "reasoning_output_tokens": reasoning_tok,
        "total_tokens": total_tok,
        "compactions": int(telemetry.get("compactions") or 0),
        "reread_count": int(telemetry.get("reread_count") or 0),
        "quota_used_percent": float(quota_primary) if quota_primary is not None else None,
        "quota_secondary_percent": float(quota_secondary) if quota_secondary is not None else None,
        "quota_delta_percent": inferred_delta,
        "saved_bytes": ledger_metrics["saved_bytes"],
        "est_tokens_saved": ledger_metrics["est_tokens_saved"],
        "ledger_events": ledger_metrics["events"],
        "mitm_requests": ledger_metrics["mitm_requests"],
        "rewritten_requests": ledger_metrics["rewritten_requests"],
    }

    rows = load_experiments(target_path)
    rows.append(entry)
    _save_experiments(target_path, rows)
    return entry


def _group_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(rows)
    if count == 0:
        return {
            "runs": 0,
            "avg_input_tokens": 0,
            "avg_uncached_input_tokens": 0,
            "avg_cached_input_tokens": 0,
            "avg_cache_hit_percent": 0.0,
            "avg_output_tokens": 0,
            "avg_compactions": 0.0,
            "avg_reread_count": 0.0,
            "avg_quota_used_percent": None,
            "avg_quota_delta_percent": None,
            "total_est_tokens_saved": 0,
        }

    in_sum = sum(int(r.get("input_tokens") or 0) for r in rows)
    uncached_sum = sum(int(r.get("uncached_input_tokens") or 0) for r in rows)
    cached_sum = sum(int(r.get("cached_input_tokens") or 0) for r in rows)
    out_sum = sum(int(r.get("output_tokens") or 0) for r in rows)
    comp_sum = sum(int(r.get("compactions") or 0) for r in rows)
    reread_sum = sum(int(r.get("reread_count") or 0) for r in rows)
    saved_sum = sum(int(r.get("est_tokens_saved") or 0) for r in rows)

    q_used = [float(r["quota_used_percent"]) for r in rows if r.get("quota_used_percent") is not None]
    q_delta = [float(r["quota_delta_percent"]) for r in rows if r.get("quota_delta_percent") is not None]

    return {
        "runs": count,
        "avg_input_tokens": round(in_sum / count),
        "avg_uncached_input_tokens": round(uncached_sum / count),
        "avg_cached_input_tokens": round(cached_sum / count),
        "avg_cache_hit_percent": round((cached_sum / in_sum) * 100.0, 2) if in_sum > 0 else 0.0,
        "avg_output_tokens": round(out_sum / count),
        "avg_compactions": round(comp_sum / count, 2),
        "avg_reread_count": round(reread_sum / count, 2),
        "avg_quota_used_percent": round(sum(q_used) / len(q_used), 2) if q_used else None,
        "avg_quota_delta_percent": round(sum(q_delta) / len(q_delta), 2) if q_delta else None,
        "total_est_tokens_saved": saved_sum,
    }


def _pct_change(baseline_val: float | int | None, treatment_val: float | int | None) -> float | None:
    if baseline_val is None or treatment_val is None or baseline_val == 0:
        return None
    return round(((float(treatment_val) - float(baseline_val)) / float(baseline_val)) * 100.0, 2)


def summarize_experiments(
    ledger_path: Path,
    *,
    exp_path: Path | None = None,
) -> dict[str, Any]:
    """Return per-cohort averages and baseline-vs-treatment deltas."""
    target_path = exp_path or experiments_path(ledger_path)
    rows = load_experiments(target_path)

    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        label = str(row.get("label") or "treatment").lower()
        groups.setdefault(label, []).append(row)

    summary_groups = {label: _group_stats(group_rows) for label, group_rows in groups.items()}

    comparison: dict[str, Any] = {}
    base = summary_groups.get("baseline")
    treat = summary_groups.get("treatment")
    if base and treat:
        comparison = {
            "input_tokens_delta_percent": _pct_change(
                base["avg_input_tokens"], treat["avg_input_tokens"]
            ),
            "uncached_input_tokens_delta_percent": _pct_change(
                base["avg_uncached_input_tokens"], treat["avg_uncached_input_tokens"]
            ),
            "output_tokens_delta_percent": _pct_change(
                base["avg_output_tokens"], treat["avg_output_tokens"]
            ),
            "cache_hit_delta_points": round(
                treat["avg_cache_hit_percent"] - base["avg_cache_hit_percent"], 2
            ),
            "quota_delta_percent_change": _pct_change(
                base["avg_quota_delta_percent"], treat["avg_quota_delta_percent"]
            ),
        }

    return {
        "total_runs": len(rows),
        "groups": summary_groups,
        "comparison": comparison,
        "runs": list(reversed(rows[-20:])),
    }


def clear_experiments(ledger_path: Path, *, exp_path: Path | None = None) -> None:
    """Delete recorded experiment runs."""
    target_path = exp_path or experiments_path(ledger_path)
    if target_path.exists():
        target_path.unlink()
