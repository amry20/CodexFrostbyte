"""mitmproxy addon for OpenAI Codex Responses API (HTTP POST & WebSocket)."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

_SRC_DIR = str(Path(__file__).resolve().parents[1])
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from codex_frostbyte.config import Config
from codex_frostbyte.ledger import record_mitm_activity, record_saving
from codex_frostbyte.responses_summarizer import (
    FrozenPrefixStore,
    SessionShadowStore,
    ToolCallTracker,
    _is_protected_protocol_item,
    compact_full_history_payload,
    summarize_delta_payload,
    summarize_responses_payload,
)

_CFG = Config.from_env()
_STORE = FrozenPrefixStore(
    path=_CFG.cache_dir / "frozen-prefixes.json" if _CFG.cache_enabled else None,
)
_TRACKER = ToolCallTracker()
_SHADOW = SessionShadowStore(state_dir=_CFG.cache_dir / "shadow")
_FLOW_SESSION_IDS: OrderedDict[int, str] = OrderedDict()
_FLOW_REQUEST_IDS: OrderedDict[int, deque[str]] = OrderedDict()


def _remember_request(flow: Any) -> str:
    request_id = uuid4().hex
    fid = id(flow)
    pending = _FLOW_REQUEST_IDS.setdefault(fid, deque())
    pending.append(request_id)
    _FLOW_REQUEST_IDS.move_to_end(fid)
    while len(_FLOW_REQUEST_IDS) > 512:
        _FLOW_REQUEST_IDS.popitem(last=False)
    return request_id


def _completed_request(flow: Any) -> str:
    pending = _FLOW_REQUEST_IDS.get(id(flow))
    if pending is None:
        return ""
    if len(pending) != 1:
        pending.clear()
        return ""
    return pending.popleft()


def _remember_flow_session(flow: Any, session_id: str) -> None:
    if flow is None or not session_id:
        return
    fid = id(flow)
    _FLOW_SESSION_IDS[fid] = session_id
    _FLOW_SESSION_IDS.move_to_end(fid)
    while len(_FLOW_SESSION_IDS) > 512:
        _FLOW_SESSION_IDS.popitem(last=False)


def _extract_session_id(flow: Any = None, payload: dict[str, Any] | None = None) -> str:
    """Resolve Codex session_id from payload fields, request headers, or flow cache."""
    if isinstance(payload, dict):
        for key in ("prompt_cache_key", "session_id", "conversation_id"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                sid = val.strip()
                if not sid.startswith("frostbyte-"):
                    _remember_flow_session(flow, sid)
                    return sid
        meta = payload.get("metadata")
        if isinstance(meta, dict):
            for key in ("session_id", "conversation_id"):
                val = meta.get(key)
                if isinstance(val, str) and val.strip():
                    sid = val.strip()
                    _remember_flow_session(flow, sid)
                    return sid
        resp_obj = payload.get("response")
        if isinstance(resp_obj, dict):
            for key in ("prompt_cache_key", "session_id"):
                val = resp_obj.get(key)
                if isinstance(val, str) and val.strip() and not val.strip().startswith("frostbyte-"):
                    sid = val.strip()
                    _remember_flow_session(flow, sid)
                    return sid

    req = getattr(flow, "request", None) if flow is not None else None
    headers = getattr(req, "headers", None) if req is not None else None
    if headers is not None and hasattr(headers, "get"):
        for hdr in ("session_id", "conversation_id", "x-codex-session-id", "x-session-id"):
            val = headers.get(hdr)
            if isinstance(val, str) and val.strip():
                sid = val.strip()
                _remember_flow_session(flow, sid)
                return sid

    if flow is not None:
        return _FLOW_SESSION_IDS.get(id(flow), "")
    return ""


def _with_stable_prompt_cache_key(payload: dict[str, Any], cfg: Config) -> dict[str, Any] | None:
    """Group Codex sessions by model for an opt-in cache-routing experiment."""
    original = payload.get("prompt_cache_key")
    model = payload.get("model")
    if not cfg.stable_prompt_cache_key or not isinstance(original, str) or not original:
        return None
    if not isinstance(model, str) or not model:
        return None
    model_hash = hashlib.sha256(model.encode("utf-8")).hexdigest()[:20]
    stable_key = f"frostbyte-v1-{model_hash}"
    if original == stable_key:
        return None
    updated = payload.copy()
    updated["prompt_cache_key"] = stable_key
    return updated


def _is_codex_host(url: str) -> bool:
    lower = url.lower()
    return "chatgpt.com" in lower or "openai.com" in lower


def _is_codex_responses_url(url: str) -> bool:
    return "/responses" in url and _is_codex_host(url)


def _supports_server_compaction(url: str) -> bool:
    parsed = urlsplit(url)
    # ChatGPT/Codex Responses Lite rejects context_management. Only the public API supports it.
    return parsed.hostname == "api.openai.com" and parsed.path == "/v1/responses"


def _with_server_compaction(
    payload: dict[str, Any], cfg: Config, *, url: str = ""
) -> dict[str, Any] | None:
    """Opt in to Responses server compaction without pruning client-owned history."""
    if payload.get("type") == "response.append" or (url and not _supports_server_compaction(url)):
        return None
    threshold = cfg.server_compact_threshold
    if threshold < 20_000 or "context_management" in payload:
        return None
    updated = dict(payload)
    updated["context_management"] = [
        {"type": "compaction", "compact_threshold": threshold}
    ]
    return updated


def _apply_active_session_id(payload: dict[str, Any], active_sid: str) -> dict[str, Any]:
    """Rewrite session routing fields in payload when a session has rolled over."""
    out = dict(payload)
    for key in ("prompt_cache_key", "session_id", "conversation_id"):
        if key in out or key == "prompt_cache_key":
            out[key] = active_sid
    return out


def _handle_responses_request_payload(
    payload: dict[str, Any],
    raw_bytes: int,
    url: str,
    source: str,
    *,
    cfg: Config | None = None,
    store: FrozenPrefixStore | None = None,
    tracker: ToolCallTracker | None = None,
    shadow: SessionShadowStore | None = None,
    session_id: str = "",
    request_id: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Process a Responses API request payload, condensing old turns or rolling over session if eligible."""
    active_cfg = cfg or _CFG
    active_store = store or _STORE
    active_tracker = tracker or _TRACKER
    active_shadow = shadow or _SHADOW
    resolved_sid = session_id or _extract_session_id(payload=payload)
    items = payload.get("input")
    if not isinstance(items, list):
        return None, {"rewritten": False}

    active_tracker.record_from_input_items(items)

    if (
        resolved_sid
        and active_cfg.auto_rollover_enabled
        and active_shadow.should_rollover(resolved_sid, active_cfg.auto_rollover_token_limit, payload)
    ):
        rolled_payload, new_sid, roll_stats = active_shadow.build_rollover_payload(
            resolved_sid,
            payload,
            tail_keep=active_cfg.auto_rollover_tail_keep,
        )
        if roll_stats.get("rewritten"):
            condensed_roll, _ = summarize_delta_payload(
                rolled_payload,
                output_threshold=active_cfg.delta_output_threshold,
                output_budget=active_cfg.delta_output_budget,
                call_metadata=active_tracker.snapshot_metadata(),
                file_threshold=active_cfg.delta_file_threshold,
                file_budget=active_cfg.delta_file_budget,
            )
            final_roll = condensed_roll if isinstance(condensed_roll, dict) else rolled_payload
            serialized = json.dumps(final_roll, ensure_ascii=False)
            new_bytes = len(serialized.encode("utf-8"))
            record_saving(
                active_cfg.ledger_path,
                source=source,
                command=url,
                original_bytes=raw_bytes,
                condensed_bytes=new_bytes,
                rewritten=True,
                input_items=len(items),
                status="auto-rollover",
                session_id=new_sid,
                request_id=request_id,
            )
            return final_roll, roll_stats

    active_sid = active_shadow.active_session_id(resolved_sid) or resolved_sid
    sid_rotated = bool(resolved_sid and active_sid and active_sid != resolved_sid)
    working_payload = _apply_active_session_id(payload, active_sid) if sid_rotated else payload

    if working_payload.get("previous_response_id"):
        replay_trimmed = False
        replay_miss: list[str] = []
        original_item_count = len(items)
        if resolved_sid and active_cfg.rewrite_cached_history:
            replay_cut = active_shadow.replay_cut(
                resolved_sid, str(working_payload["previous_response_id"]), items,
                miss_reason=replay_miss,
            )
            if replay_cut:
                working_payload = dict(working_payload)
                items = [it for it in items[:replay_cut] if _is_protected_protocol_item(it)] + items[replay_cut:]
                working_payload["input"] = items
                replay_trimmed = len(items) < original_item_count
        if (
            active_cfg.rewrite_cached_history
            and active_cfg.auto_compact_enabled
            and resolved_sid
            and (
                len(items) >= active_cfg.auto_compact_min_items
                or raw_bytes >= active_cfg.auto_compact_min_chars
            )
            and active_shadow.is_full_history_reset(resolved_sid, items, working_payload)
        ):
            reset_payload, reset_stats = compact_full_history_payload(
                working_payload,
                store=active_store,
                min_items=active_cfg.auto_compact_min_items,
                min_chars=active_cfg.auto_compact_min_chars,
                tail_keep=active_cfg.auto_compact_tail_keep,
                delta_threshold=active_cfg.delta_output_threshold,
                delta_budget=active_cfg.delta_output_budget,
                file_threshold=active_cfg.delta_file_threshold,
                file_budget=active_cfg.delta_file_budget,
            )
            if reset_stats.get("rewritten"):
                reset_payload.pop("previous_response_id", None)
                active_shadow.backfill_context(resolved_sid, reset_payload)
                active_shadow.record_request(resolved_sid, reset_payload)
                serialized = json.dumps(reset_payload, ensure_ascii=False)
                new_bytes = len(serialized.encode("utf-8"))
                record_saving(
                    active_cfg.ledger_path,
                    source=source,
                    command=url,
                    original_bytes=raw_bytes,
                    condensed_bytes=new_bytes,
                    rewritten=True,
                    input_items=len(items),
                    status="ws-reset-compacted" if reset_stats.get("auto_compacted") else "ws-reset-condensed",
                    session_id=active_sid,
                    request_id=request_id,
                )
                return reset_payload, reset_stats

        call_meta = active_tracker.snapshot_metadata()
        pending_ids = {
            str(it.get("call_id") or "")
            for it in items
            if isinstance(it, dict)
            and it.get("type") in {"function_call_output", "custom_tool_call_output"}
            and active_tracker.is_pending(str(it.get("call_id") or ""))
        }
        # A large replay without saved session context cannot drop
        # previous_response_id. Condense old tool outputs only, preserving
        # the response chain, instructions, calls, and pending outputs.
        if (
            active_cfg.rewrite_cached_history
            and active_cfg.auto_compact_enabled
            and resolved_sid
            and len(items) >= active_cfg.auto_compact_min_items
            and raw_bytes >= active_cfg.auto_compact_min_chars
            and not active_shadow.should_preserve_cache(resolved_sid, active_cfg.auto_rollover_token_limit)
        ):
            replay_payload, replay_stats = summarize_responses_payload(
                working_payload,
                store=active_store,
                tail_keep=active_cfg.auto_compact_tail_keep,
                tool_outputs_only=True,
                prune_completed_tools=True,
                preserve_call_ids=pending_ids,
            )
            if replay_stats.get("rewritten"):
                new_bytes = len(json.dumps(replay_payload, ensure_ascii=False).encode("utf-8"))
                if new_bytes <= raw_bytes * 0.9:
                    for call_id in pending_ids:
                        active_tracker.mark_output_seen(call_id)
                    active_shadow.record_request(resolved_sid, replay_payload)
                    record_saving(
                        active_cfg.ledger_path,
                        source=source,
                        command=url,
                        original_bytes=raw_bytes,
                        condensed_bytes=new_bytes,
                        rewritten=True,
                        input_items=len(items),
                        status="ws-replay-tools-condensed",
                        strategy=("replay:" + replay_miss[0]) if replay_miss else None,
                        session_id=active_sid,
                        request_id=request_id,
                    )
                    return replay_payload, replay_stats
        batch_payload, batch_stats = (working_payload, {"rewritten": False})
        if active_cfg.rewrite_cached_history and len(items) == 1:
            batch_payload, batch_stats = summarize_responses_payload(
                working_payload, store=active_store, tool_outputs_only=True
            )
        # Only condense multi-item deltas when tracker confirmed the call_ids
        # as newly returned from the server; older items must retain cache identity.
        # After a proxy restart, ToolCallTracker starts empty so pending_ids is
        # empty; still condense oversized tool outputs on large multi-item payloads.
        should_condense_delta = (
            len(items) == 1
            or bool(pending_ids)
            or (
                active_cfg.rewrite_cached_history
                and (
                    len(items) >= active_cfg.auto_compact_min_items
                    or raw_bytes >= active_cfg.auto_compact_min_chars
                )
            )
        )
        if should_condense_delta:
            new_payload, delta_stats = summarize_delta_payload(
                batch_payload,
                output_threshold=active_cfg.delta_output_threshold,
                output_budget=active_cfg.delta_output_budget,
                call_metadata=call_meta,
                only_call_ids=pending_ids if (len(items) > 1 and pending_ids) else None,
                file_threshold=active_cfg.delta_file_threshold,
                file_budget=active_cfg.delta_file_budget,
            )
        else:
            new_payload, delta_stats = batch_payload, {"rewritten": False}

        for it in items:
            if isinstance(it, dict) and it.get("type") in {"function_call_output", "custom_tool_call_output"}:
                active_tracker.mark_output_seen(str(it.get("call_id") or ""))

        if replay_trimmed or batch_stats.get("rewritten") or delta_stats.get("rewritten"):
            active_shadow.record_request(resolved_sid, new_payload)
            serialized = json.dumps(new_payload, ensure_ascii=False)
            new_bytes = len(serialized.encode("utf-8"))
            record_saving(
                active_cfg.ledger_path,
                source=source,
                command=url,
                original_bytes=raw_bytes,
                condensed_bytes=new_bytes,
                rewritten=True,
                input_items=original_item_count,
                status="delta-replay-trimmed" if replay_trimmed else ("delta-batch-condensed" if batch_stats.get("rewritten") else "delta-condensed"),
                strategy=("replay:" + replay_miss[0]) if replay_miss else None,
                session_id=active_sid,
                request_id=request_id,
            )
            return new_payload, {
                "rewritten": True,
                "saved_chars": max(0, len(json.dumps(payload, ensure_ascii=False)) - len(serialized)),
            }
        active_shadow.record_request(resolved_sid, working_payload)
        record_saving(
            active_cfg.ledger_path,
            source=source,
            command=url,
            original_bytes=raw_bytes,
            condensed_bytes=raw_bytes,
            rewritten=sid_rotated,
            input_items=len(items),
            status="delta-passthrough",
            session_id=active_sid,
            request_id=request_id,
        )
        return (working_payload, {"rewritten": True, "saved_chars": 0}) if sid_rotated else (None, {"rewritten": False})

    if not active_cfg.rewrite_cached_history:
        new_payload, stats = working_payload, {"rewritten": False, "saved_chars": 0}
    elif (
        active_cfg.auto_compact_enabled
        and resolved_sid
        and raw_bytes < active_cfg.auto_rollover_token_limit * 16
        and active_shadow.should_preserve_cache(resolved_sid, active_cfg.auto_rollover_token_limit)
    ):
        new_payload, stats = working_payload, {"rewritten": False, "saved_chars": 0, "cache_preserved": True}
    elif active_cfg.auto_compact_enabled:
        new_payload, stats = compact_full_history_payload(
            working_payload,
            store=active_store,
            min_items=active_cfg.auto_compact_min_items,
            min_chars=active_cfg.auto_compact_min_chars,
            tail_keep=active_cfg.auto_compact_tail_keep,
            delta_threshold=active_cfg.delta_output_threshold,
            delta_budget=active_cfg.delta_output_budget,
            file_threshold=active_cfg.delta_file_threshold,
            file_budget=active_cfg.delta_file_budget,
        )
    else:
        new_payload, stats = summarize_responses_payload(working_payload, store=active_store)
    if stats.get("rewritten"):
        active_shadow.record_request(resolved_sid, new_payload)
        serialized = json.dumps(new_payload, ensure_ascii=False)
        new_bytes = len(serialized.encode("utf-8"))
        status_label = "auto-compacted" if stats.get("auto_compacted") else "condensed"
        record_saving(
            active_cfg.ledger_path,
            source=source,
            command=url,
            original_bytes=raw_bytes,
            condensed_bytes=new_bytes,
            rewritten=True,
            input_items=len(items),
            status=status_label,
            session_id=active_sid,
            request_id=request_id,
        )
        return new_payload, stats

    active_shadow.record_request(resolved_sid, working_payload)
    record_saving(
        active_cfg.ledger_path,
        source=source,
        command=url,
        original_bytes=raw_bytes,
        condensed_bytes=raw_bytes,
        rewritten=sid_rotated,
        input_items=len(items),
        status="passthrough",
        strategy="cache-preserved" if stats.get("cache_preserved") else None,
        session_id=active_sid,
        request_id=request_id,
    )
    return (working_payload, {"rewritten": True, "saved_chars": 0}) if sid_rotated else (None, stats)


def _record_usage_from_event(
    payload: dict[str, Any],
    url: str,
    source: str,
    *,
    cfg: Config | None = None,
    shadow: SessionShadowStore | None = None,
    session_id: str = "",
    request_id: str = "",
) -> None:
    """Record server-reported prompt, cached, and output tokens from completion events."""
    active_cfg = cfg or _CFG
    active_shadow = shadow or _SHADOW
    if payload.get("type") not in {"response.completed", "response.done"}:
        return
    resp_obj = payload.get("response")
    if not isinstance(resp_obj, dict):
        return
    resolved_sid = session_id or _extract_session_id(payload=payload)
    rollover_report: dict[str, Any] | None = None
    if resolved_sid:
        active_shadow.record_response(resolved_sid, resp_obj)
        rollover_report = active_shadow.pop_rollover_report(resolved_sid)
    effective_sid = active_shadow.active_session_id(resolved_sid) or resolved_sid
    usage = resp_obj.get("usage")
    if not isinstance(usage, dict):
        return

    prompt_toks = int(usage.get("input_tokens") or 0)
    details = usage.get("input_tokens_details") or {}
    cached_toks = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
    output_toks = int(usage.get("output_tokens") or 0)
    output_details = usage.get("output_tokens_details") or {}
    reasoning_toks = (
        int(output_details.get("reasoning_tokens") or 0)
        if isinstance(output_details, dict) and "reasoning_tokens" in output_details
        else None
    )
    if prompt_toks > 0 or output_toks > 0:
        record_saving(
            active_cfg.ledger_path,
            source=source,
            command=url,
            original_bytes=0,
            condensed_bytes=0,
            prompt_tokens=prompt_toks,
            cached_tokens=cached_toks,
            output_tokens=output_toks,
            reasoning_tokens=reasoning_toks,
            model=str(resp_obj.get("model") or ""),
            status="usage",
            session_id=effective_sid,
            request_id=request_id,
        )
    if isinstance(rollover_report, dict):
        record_saving(
            active_cfg.ledger_path,
            source="mitm_rollover",
            command=url,
            original_bytes=0,
            condensed_bytes=0,
            prompt_tokens=int(rollover_report.get("post_rollover_input_tokens") or 0),
            model=str(resp_obj.get("model") or ""),
            strategy=(
                f"saved={rollover_report.get('token_savings_pct', 0.0)}% "
                f"repeat={rollover_report.get('repeated_tool_calls', 0)}"
            ),
            status="rollover-measured",
            session_id=effective_sid,
            request_id=request_id,
        )


def _has_completion_usage(payload: dict[str, Any]) -> bool:
    if payload.get("type") not in {"response.completed", "response.done"}:
        return False
    response = payload.get("response")
    return isinstance(response, dict) and isinstance(response.get("usage"), dict)


def request(flow: Any) -> None:
    """Intercept HTTP requests for Codex hosts and condense POST /responses payloads."""
    if _CFG.bypass:
        return
    req = getattr(flow, "request", None)
    if req is None:
        return
    url = getattr(req, "pretty_url", "") or getattr(req, "url", "")
    method = str(getattr(req, "method", "") or "HTTP")
    is_resp = _is_codex_responses_url(url)
    if _is_codex_host(url):
        record_mitm_activity(_CFG.ledger_path, method=method, url=url, is_responses=is_resp)
    if method != "POST" or not is_resp:
        return
    raw = req.get_text(strict=False)
    if not raw:
        return
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(payload, dict) or "input" not in payload:
        return

    session_id = _extract_session_id(flow, payload)
    request_id = _remember_request(flow)
    new_payload, _stats = _handle_responses_request_payload(
        payload,
        len(raw.encode("utf-8")),
        url,
        "mitm_http",
        session_id=session_id,
        request_id=request_id,
    )
    active_sid = _SHADOW.active_session_id(session_id) or session_id
    if session_id and active_sid and active_sid != session_id:
        headers = getattr(req, "headers", None)
        if headers is not None:
            for hdr in ("session_id", "conversation_id", "x-codex-session-id", "x-session-id"):
                if hdr in headers:
                    headers[hdr] = active_sid
    outbound = _with_server_compaction(new_payload or payload, _CFG, url=url)
    sid_rotated = bool(session_id and active_sid and active_sid != session_id)
    cache_outbound = None if sid_rotated else _with_stable_prompt_cache_key(outbound or new_payload or payload, _CFG)
    if cache_outbound is not None or outbound is not None or new_payload is not None:
        req.set_text(json.dumps(cache_outbound or outbound or new_payload, ensure_ascii=False))


def response(flow: Any) -> None:
    """Inspect HTTP POST /responses replies (JSON or SSE) for usage telemetry."""
    if _CFG.bypass:
        return
    req = getattr(flow, "request", None)
    resp = getattr(flow, "response", None)
    if req is None or resp is None or getattr(req, "method", "") != "POST":
        return
    url = getattr(req, "pretty_url", "") or getattr(req, "url", "")
    if not _is_codex_responses_url(url):
        return
    session_id = _extract_session_id(flow)
    try:
        raw = resp.get_text(strict=False)
        if not raw:
            return

        stripped = raw.lstrip()
        if stripped.startswith("{"):
            try:
                payload = json.loads(stripped)
                if isinstance(payload, dict):
                    _TRACKER.record_from_response_event(payload)
                    _record_usage_from_event(payload, url, "mitm_usage", session_id=session_id, request_id=_completed_request(flow) if _has_completion_usage(payload) else "")
                    return
            except json.JSONDecodeError:
                pass

        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data_part = line[5:].strip()
            if not data_part or data_part == "[DONE]":
                continue
            try:
                payload = json.loads(data_part)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                _TRACKER.record_from_response_event(payload)
                _record_usage_from_event(payload, url, "mitm_usage", session_id=session_id, request_id=_completed_request(flow) if _has_completion_usage(payload) else "")
    finally:
        _FLOW_SESSION_IDS.pop(id(flow), None)
        _FLOW_REQUEST_IDS.pop(id(flow), None)


def websocket_message(flow: Any) -> None:
    """Intercept Codex Responses API WebSocket frames (client requests & usage replies)."""
    if _CFG.bypass:
        return
    ws = getattr(flow, "websocket", None)
    msgs = getattr(ws, "messages", None)
    if not ws or not msgs:
        return
    req = getattr(flow, "request", None)
    url = getattr(req, "pretty_url", "") or getattr(req, "url", "") if req is not None else ""
    if not _is_codex_responses_url(url):
        return

    msg = msgs[-1]
    if not getattr(msg, "is_text", False):
        return
    raw = getattr(msg, "text", "")
    if not raw:
        return
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(payload, dict):
        return

    session_id = _extract_session_id(flow, payload)
    if getattr(msg, "from_client", False):
        record_mitm_activity(_CFG.ledger_path, method="WS", url=url, is_responses=True)
        if payload.get("type") in {"response.create", "response.append"} or "input" in payload:
            request_id = _remember_request(flow) if isinstance(payload.get("input"), list) else ""
            new_payload, _stats = _handle_responses_request_payload(
                payload,
                len(raw.encode("utf-8")),
                url,
                "mitm_ws",
                session_id=session_id,
                request_id=request_id,
            )
            outbound = _with_server_compaction(new_payload or payload, _CFG, url=url)
            active_sid = _SHADOW.active_session_id(session_id) or session_id
            sid_rotated = bool(session_id and active_sid and active_sid != session_id)
            cache_outbound = None if sid_rotated else _with_stable_prompt_cache_key(outbound or new_payload or payload, _CFG)
            if cache_outbound is not None or outbound is not None or new_payload is not None:
                msg.content = json.dumps(cache_outbound or outbound or new_payload, ensure_ascii=False).encode("utf-8")
    else:
        _TRACKER.record_from_response_event(payload)
        _record_usage_from_event(payload, url, "mitm_usage", session_id=session_id, request_id=_completed_request(flow) if _has_completion_usage(payload) else "")


def websocket_end(flow: Any) -> None:
    """Release cached flow-to-session mapping when a WebSocket closes."""
    _FLOW_SESSION_IDS.pop(id(flow), None)
    _FLOW_REQUEST_IDS.pop(id(flow), None)
