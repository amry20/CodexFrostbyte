"""Web Monitor Dashboard & JSON API for CodexFrostByte."""

from __future__ import annotations

import json
import socket
import time
from collections import OrderedDict, deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config, codex_home
from .experiments import summarize_experiments
from .handoff import build_handoff_summary, find_latest_session, read_session_telemetry
from .ledger import read_mitm_activity, summarize_ledger
from .installer import hook_review_recorded

_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _is_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    """Return True if a TCP port is accepting connections."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def collect_stats(config: Config, mitm_port: int = 8083) -> dict[str, Any]:
    """Collect aggregate savings, Layer 1 vs Layer 2 breakdown, and recent events."""
    summary = summarize_ledger(config.ledger_path)
    recent: list[dict[str, Any]] = []
    hook_saved = 0
    mitm_saved = 0
    cache_hits = 0
    mitm_requests = 0
    mitm_rewritten = 0
    mitm_auto_compacts = 0
    prompt_tokens = 0
    cached_tokens = 0
    output_tokens = 0

    if config.ledger_path.is_file():
        with config.ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        for ln in lines:
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            saved = int(ev.get("est_tokens_saved") or ev.get("tokens_saved") or 0)
            src = str(ev.get("source", ""))
            if src.startswith("mitm"):
                mitm_saved += saved
            else:
                hook_saved += saved
            if src in {"mitm_ws", "mitm_http", "mitm_responses"}:
                mitm_requests += 1
                if ev.get("rewritten") is True:
                    mitm_rewritten += 1
                if ev.get("status") == "auto-compacted":
                    mitm_auto_compacts += 1
            prompt_tokens += int(ev.get("prompt_tokens") or 0)
            cached_tokens += int(ev.get("cached_tokens") or 0)
            output_tokens += int(ev.get("output_tokens") or 0)
            if ev.get("cache_hit"):
                cache_hits += 1
        for ln in lines[-30:][::-1]:
            try:
                recent.append(json.loads(ln))
            except json.JSONDecodeError:
                continue

    mitm_online = _is_port_open("127.0.0.1", mitm_port)
    activity = read_mitm_activity(config.ledger_path)
    mitm_codex_requests = max(int(activity["total_codex_requests"]), mitm_requests)
    last_seen_ts = activity["last_seen_ts"]
    last_seen_age_s = max(0, int(time.time() - last_seen_ts)) if last_seen_ts is not None else None
    last_endpoint = f"{activity['last_method']} {activity['last_url']}".strip()
    mitm_connected = bool(mitm_online and int(activity["responses_requests"]) > 0)

    return {
        "events": summary.get("events", 0),
        "original_bytes": summary.get("original_bytes", 0),
        "condensed_bytes": summary.get("condensed_bytes", 0),
        "tokens_saved": summary.get("est_tokens_saved", 0),
        "hook_tokens_saved": hook_saved,
        "mitm_tokens_saved": mitm_saved,
        "mitm_requests": mitm_requests,
        "mitm_rewritten": mitm_rewritten,
        "mitm_auto_compacts": mitm_auto_compacts,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "uncached_tokens": max(0, prompt_tokens - cached_tokens),
        "output_tokens": output_tokens,
        "cache_hits": cache_hits,
        "mitm_port": mitm_port,
        "mitm_online": mitm_online,
        "mitm_connected": mitm_connected,
        "mitm_codex_requests": mitm_codex_requests,
        "mitm_responses_requests": int(activity["responses_requests"]),
        "mitm_last_seen_ts": last_seen_ts,
        "mitm_last_seen_age_s": last_seen_age_s,
        "mitm_last_endpoint": last_endpoint,
        "recent": recent,
    }


def _collect_session_snapshot() -> dict[str, Any]:
    """Read latest Codex session telemetry safely for dashboard display."""
    empty = {
        "session_id": "",
        "compactions": 0,
        "reread_count": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "uncached_input_tokens": 0,
        "output_tokens": 0,
        "cache_hit_pct": 0.0,
        "primary_used_percent": None,
        "secondary_used_percent": None,
    }
    try:
        session_path = find_latest_session()
        if session_path is None:
            return empty
        tel = read_session_telemetry(session_path)
    except Exception:
        return empty
    usage = tel.get("total_token_usage") or {}
    in_tok = int(usage.get("input_tokens") or 0)
    cached_tok = int(usage.get("cached_input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    rl = tel.get("rate_limits") or {}
    primary = rl.get("primary") if isinstance(rl, dict) else {}
    secondary = rl.get("secondary") if isinstance(rl, dict) else {}
    return {
        "session_id": str(tel.get("session_id") or ""),
        "compactions": int(tel.get("compactions") or 0),
        "reread_count": int(tel.get("reread_count") or 0),
        "input_tokens": in_tok,
        "cached_input_tokens": cached_tok,
        "uncached_input_tokens": max(0, in_tok - cached_tok),
        "output_tokens": out_tok,
        "cache_hit_pct": round((cached_tok / in_tok) * 100.0, 1) if in_tok > 0 else 0.0,
        "primary_used_percent": primary.get("used_percent") if isinstance(primary, dict) else None,
        "secondary_used_percent": secondary.get("used_percent") if isinstance(secondary, dict) else None,
    }


def collect_metrics(config: Config, mitm_port: int = 8083) -> dict[str, Any]:
    """Adapt Codex ledger data to the shared Frostbyte dashboard layout."""
    stats = collect_stats(config, mitm_port=mitm_port)
    cli_recent: deque[dict[str, Any]] = deque(maxlen=30)
    mitm_recent: deque[dict[str, Any]] = deque(maxlen=30)
    usage_recent: deque[dict[str, Any]] = deque(maxlen=30)
    top: dict[str, dict[str, Any]] = {}
    cli_raw = cli_out = mitm_raw = mitm_out = 0
    cli_commands = mitm_requests = mitm_rewrites = 0
    usage_turns = prompt_tokens = cached_tokens = output_tokens = reasoning_tokens = 0
    reasoning_available = False
    pending_requests: OrderedDict[str, dict[str, Any]] = OrderedDict()
    paired_usage = {"responses": 0, "rewritten_responses": 0, "rewritten_uncached_tokens": 0,
                    "passthrough_responses": 0, "passthrough_uncached_tokens": 0}

    if config.ledger_path.is_file():
        with config.ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                source = str(row.get("source") or "")
                raw = int(row.get("original_bytes") or 0)
                out = int(row.get("condensed_bytes") or 0)
                saved = int(row.get("est_tokens_saved") or 0)
                if source in {"exec", "cache", "hook"}:
                    cli_commands += 1
                    cli_raw += raw
                    cli_out += out
                    cmd = str(row.get("command") or "")
                    item = top.setdefault(cmd, {"cmd": cmd, "count": 0, "raw_bytes": 0, "out_bytes": 0, "est_tokens_saved": 0})
                    item["count"] += 1
                    item["raw_bytes"] += raw
                    item["out_bytes"] += out
                    item["est_tokens_saved"] += saved
                    cli_recent.append({
                        "ts": row.get("ts"), "cmd": cmd, "raw_bytes": raw,
                        "out_bytes": out, "est_tokens_saved": saved,
                        "cached": bool(row.get("cache_hit")),
                        "exit_code": int(row.get("exit_code") or 0),
                        "strategy": str(row.get("strategy") or ("condensed" if saved else "passthrough")),
                    })
                elif source in {"mitm_ws", "mitm_http", "mitm_responses"}:
                    mitm_requests += 1
                    mitm_rewrites += bool(row.get("rewritten"))
                    mitm_raw += raw
                    mitm_out += out
                    request_id = str(row.get("request_id") or "")
                    if request_id:
                        pending_requests[request_id] = {
                            "rewritten": bool(row.get("rewritten")),
                            "status": str(row.get("status") or "passthrough"),
                        }
                        if len(pending_requests) > 2048:
                            pending_requests.popitem(last=False)
                    mitm_recent.append({
                        "ts": row.get("ts"), "messages": int(row.get("input_items") or 0),
                        "raw_bytes": raw, "out_bytes": out,
                        "status": str(row.get("status") or "passthrough"),
                        "rewritten": bool(row.get("rewritten")),
                    })
                elif source == "mitm_usage" and str(row.get("status") or "") != "rollover-measured":
                    usage_turns += 1
                    prompt = int(row.get("prompt_tokens") or 0)
                    cached = int(row.get("cached_tokens") or 0)
                    output = int(row.get("output_tokens") or 0)
                    reasoning = int(row.get("reasoning_tokens") or 0)
                    prompt_tokens += prompt
                    cached_tokens += cached
                    output_tokens += output
                    reasoning_tokens += reasoning
                    reasoning_available |= "reasoning_tokens" in row
                    request_id = str(row.get("request_id") or "")
                    matched = pending_requests.pop(request_id, None) if request_id else None
                    if matched is not None:
                        paired_usage["responses"] += 1
                        kind = "rewritten" if matched["rewritten"] else "passthrough"
                        paired_usage[f"{kind}_responses"] += 1
                        paired_usage[f"{kind}_uncached_tokens"] += max(0, prompt - cached)
                    usage_recent.append({
                        "ts": row.get("ts"), "model": str(row.get("model") or "-"),
                        "prompt_tokens": prompt, "cached_tokens": cached,
                        "uncached_tokens": max(0, prompt - cached),
                        "output_tokens": output, "reasoning_tokens": reasoning,
                        "reasoning_available": "reasoning_tokens" in row,
                        "request_status": matched["status"] if matched else None,
                    })

    home = codex_home()
    hooks_path = home / "hooks.json"
    config_path = home / "config.toml"
    hooks_text = hooks_path.read_text(encoding="utf-8", errors="replace") if hooks_path.is_file() else ""
    config_text = config_path.read_text(encoding="utf-8", errors="replace") if config_path.is_file() else ""
    hook_configured = "codex_frostbyte hook" in hooks_text and "hooks = true" in config_text
    hook_reviewed = hook_review_recorded(home) if hook_configured else False
    issues = [] if hook_reviewed else ["Review CodexFrostByte hook in /hooks" if hook_configured else "CodexFrostByte hook is not configured"]
    top_commands = sorted(top.values(), key=lambda item: (-item["est_tokens_saved"], -item["count"]))[:10]
    recent_mitm = list(reversed(mitm_recent))
    usage = {
        "turns": usage_turns,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "uncached_tokens": max(0, prompt_tokens - cached_tokens),
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "reasoning_available": reasoning_available,
        "avg_output_per_turn": round(output_tokens / usage_turns) if usage_turns else 0,
        "cache_hit_pct": round(100 * cached_tokens / prompt_tokens, 1) if prompt_tokens else 0,
        "paired": paired_usage,
        "recent": list(reversed(usage_recent)),
    }
    return {
        "version": __version__,
        "runtime": {
            "plugin_healthy": hook_reviewed, "plugin_issues": issues,
            "mitm_active": stats["mitm_online"], "mitm_port": mitm_port,
            "mitm_connected": stats["mitm_connected"],
        },
        "totals": {
            "est_tokens_saved": stats["tokens_saved"],
            "cli_tokens_saved": stats["hook_tokens_saved"],
            "mitm_tokens_saved": stats["mitm_tokens_saved"],
        },
        "cli": {
            "summary": {
                "total_est_tokens_saved": stats["hook_tokens_saved"],
                "savings_percent": round(100 * max(0, cli_raw - cli_out) / cli_raw, 1) if cli_raw else 0,
                "total_commands": cli_commands, "cache_hits": stats["cache_hits"],
                "top_commands": top_commands,
            },
            "recent": list(reversed(cli_recent)),
        },
        "mitm": {
            "raw_bytes": mitm_raw, "out_bytes": mitm_out,
            "bytes_saved": max(0, mitm_raw - mitm_out),
            "est_tokens_saved": stats["mitm_tokens_saved"],
            "requests": mitm_requests, "rewrites": mitm_rewrites,
            "auto_compacts": stats["mitm_auto_compacts"],
            "responses_seen": stats["mitm_responses_requests"],
            "host_requests": stats["mitm_codex_requests"],
            "recent": recent_mitm,
            "debug_tail": [
                f"{row['status']}: {row['messages']} items, {row['raw_bytes']} -> {row['out_bytes']} bytes"
                for row in recent_mitm
            ],
            "output_usage": usage,
        },
        "session": _collect_session_snapshot(),
        "experiments": summarize_experiments(config.ledger_path),
    }


def make_handler(config: Config, mitm_port: int = 8083) -> type[BaseHTTPRequestHandler]:
    """Create an HTTP request handler bound to `config` and `mitm_port`."""

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in {"/", "/index.html"}:
                html_path = _STATIC_DIR / "dashboard.html"
                if not html_path.is_file():
                    self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"dashboard.html not found")
                    return
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", html_path.read_bytes())
                return
            if path == "/api/stats":
                payload = json.dumps(collect_stats(config, mitm_port=mitm_port)).encode("utf-8")
                self._send(HTTPStatus.OK, "application/json; charset=utf-8", payload)
                return
            if path == "/api/metrics":
                payload = json.dumps(collect_metrics(config, mitm_port=mitm_port)).encode("utf-8")
                self._send(HTTPStatus.OK, "application/json; charset=utf-8", payload)
                return
            if path == "/api/experiments":
                payload = json.dumps(summarize_experiments(config.ledger_path)).encode("utf-8")
                self._send(HTTPStatus.OK, "application/json; charset=utf-8", payload)
                return
            if path == "/api/handoff":
                session_path = find_latest_session()
                summary = build_handoff_summary(session_path) if session_path else ""
                payload = json.dumps(
                    {
                        "session_path": str(session_path) if session_path else "",
                        "summary": summary,
                    }
                ).encode("utf-8")
                self._send(HTTPStatus.OK, "application/json; charset=utf-8", payload)
                return
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not found")

    return DashboardHandler
