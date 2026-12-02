from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codex_frostbyte.condenser import condense
from codex_frostbyte.config import Config
from codex_frostbyte.content_filters import (
    classify_tool_output,
    condense_by_kind,
    filter_diff_output,
    filter_file_output,
    filter_log_output,
    filter_search_output,
    filter_web_output,
)
from codex_frostbyte.experiments import record_experiment, summarize_experiments
from codex_frostbyte.handoff import read_session_telemetry
from codex_frostbyte.mitm_addon import (
    _completed_request,
    _handle_responses_request_payload,
    _record_usage_from_event,
    _remember_request,
)
from codex_frostbyte.responses_summarizer import (
    FrozenPrefixStore,
    SessionShadowStore,
    ToolCallTracker,
    _condense_item,
    compact_full_history_payload,
    summarize_delta_payload,
)


class TestContentFilters(unittest.TestCase):
    def test_log_filter_dedups_and_keeps_error_context_and_traceback(self) -> None:
        lines = [f"2026-12-01 10:00:{i:02d} INFO Worker processed item {100 + i}" for i in range(60)]
        lines.extend(
            [
                "2026-12-01 10:01:01 INFO Preparing database transaction",
                "2026-12-01 10:01:02 DEBUG Connection pool acquired slot 4",
                "Traceback (most recent call last):",
                '  File "src/db.py", line 42, in commit',
                "    raise RuntimeError('deadlock detected')",
                "RuntimeError: deadlock detected",
                "2026-12-01 10:01:03 INFO Rollback completed cleanly",
            ]
        )
        lines.extend(f"2026-12-01 10:02:{i:02d} INFO Heartbeat ping {i}" for i in range(40))
        lines.append("FAILED (errors=1)")
        raw = "\n".join(lines)

        out, omitted = filter_log_output(raw, budget_chars=1800)
        self.assertGreater(omitted, 0)
        self.assertIn("Preparing database transaction", out)
        self.assertIn("Traceback (most recent call last):", out)
        self.assertIn('File "src/db.py", line 42, in commit', out)
        self.assertIn("RuntimeError: deadlock detected", out)
        self.assertIn("Rollback completed cleanly", out)
        self.assertIn("FAILED (errors=1)", out)
        self.assertIn("[x", out)

    def test_file_filter_preserves_order_symbols_and_line_ranges(self) -> None:
        raw_lines = ["import os", "import sys", ""]
        for i in range(4, 180):
            if i == 30:
                raw_lines.append("def authenticate_user(token: str) -> bool:")
            elif i == 90:
                raw_lines.append("class TokenManager:")
            else:
                raw_lines.append(f"    value_{i} = {i}  # padding line for file content")
        raw_lines.append("    return True")
        raw = "\n".join(raw_lines)

        self.assertEqual(classify_tool_output(raw, tool_name="read_file"), "file")
        out, omitted = filter_file_output(raw, budget_chars=1600)
        self.assertGreater(omitted, 0)
        self.assertNotIn("[x", out)
        self.assertIn("def authenticate_user(token: str) -> bool:", out)
        self.assertIn("class TokenManager:", out)
        self.assertIn("omitted", out)
        self.assertIn("read specific line range if needed", out)
        self.assertLess(out.index("def authenticate_user"), out.index("class TokenManager"))

        res = condense(raw, max_bytes=1600, kind="file", command="cat src/auth.py")
        self.assertEqual(res.strategy, "file_outline")
        self.assertLessEqual(res.out_bytes, 1600)

    def test_search_filter_groups_by_file_for_breadth(self) -> None:
        lines = [f"src/big.py:{i}: match_value_{i} = True" for i in range(1, 50)]
        lines.extend([f"src/other_{j}.py:{j}: match_other = {j}" for j in range(1, 15)])
        raw = "\n".join(lines)

        out, omitted = filter_search_output(raw, budget_chars=1400, max_per_file=3)
        self.assertGreater(omitted, 0)
        self.assertIn("[search:", out)
        self.assertIn("more matches in src/big.py", out)
        self.assertIn("src/other_1.py:1:", out)
        self.assertIn("src/other_10.py:10:", out)

    def test_diff_filter_preserves_headers_and_hunks(self) -> None:
        diff_lines = [
            "diff --git a/src/app.py b/src/app.py",
            "index 1111111..2222222 100644",
            "--- a/src/app.py",
            "+++ b/src/app.py",
            "@@ -10,40 +10,41 @@ def run():",
        ]
        diff_lines.extend(f"     unchanged_line_{i} = {i}" for i in range(30))
        diff_lines.extend(["-    old_flag = False", "+    new_flag = True"])
        diff_lines.extend(f"     trailing_line_{i} = {i}" for i in range(30))
        raw = "\n".join(diff_lines)

        out, omitted = filter_diff_output(raw, budget_chars=1000)
        self.assertGreater(omitted, 0)
        self.assertIn("diff --git a/src/app.py b/src/app.py", out)
        self.assertIn("@@ -10,40 +10,41 @@ def run():", out)
        self.assertIn("-    old_flag = False", out)
        self.assertIn("+    new_flag = True", out)

    def test_web_filter_strips_html_scripts_and_styles(self) -> None:
        html = (
            "<!DOCTYPE html><html><head><title>Docs</title>"
            "<style>body { color: red; }</style>"
            "<script>console.log('noise');</script></head>"
            "<body><h1>API Reference</h1><p>Use <code>GET /items</code> to list items.</p>"
            "<div>Footer info</div></body></html>"
        )
        self.assertEqual(classify_tool_output(html, tool_name="web_fetch"), "web")
        self.assertEqual(classify_tool_output("ok", command="curl -s https://example.com"), "web")
        self.assertEqual(classify_tool_output(html), "web")

        out, kind, _omitted = condense_by_kind(html, budget_chars=500, tool_name="web_fetch")
        self.assertEqual(kind, "web")
        self.assertIn("Docs", out)
        self.assertIn("API Reference", out)
        self.assertIn("Use GET /items to list items.", out)
        self.assertNotIn("console.log", out)
        self.assertNotIn("color: red", out)
        self.assertNotIn("<h1>", out)


class TestTrackerDeltaAndAutoCompact(unittest.TestCase):
    def test_cached_full_history_waits_until_cache_is_cold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                ledger_path=root / "ledger.jsonl",
                cache_dir=root / "cache",
                auto_rollover_enabled=False,
                auto_compact_min_items=10,
                auto_compact_min_chars=1_000,
                auto_compact_tail_keep=2,
            )
            shadow = SessionShadowStore()
            items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Start"}]}]
            for i in range(6):
                items.extend([
                    {"type": "function_call", "call_id": f"c{i}", "name": "read_file", "arguments": "{}"},
                    {"type": "function_call_output", "call_id": f"c{i}", "output": "line\n" * 100},
                ])
            items.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Summarize"}]})
            payload = {"model": "gpt-5.4", "prompt_cache_key": "cache-test", "input": items}
            raw_bytes = len(json.dumps(payload).encode("utf-8"))
            shadow.record_response("cache-test", {"usage": {"input_tokens": 30_000, "input_tokens_details": {"cached_tokens": 29_000}}})
            out, stats = _handle_responses_request_payload(
                payload, raw_bytes, "https://chatgpt.com/backend-api/codex/responses", "mitm_http",
                cfg=cfg, store=FrozenPrefixStore(), tracker=ToolCallTracker(), shadow=shadow,
                session_id="cache-test",
            )
            self.assertIsNone(out)
            self.assertTrue(stats["cache_preserved"])
            shadow.record_response("cache-test", {"usage": {"input_tokens": 30_000, "input_tokens_details": {"cached_tokens": 0}}})
            out, stats = _handle_responses_request_payload(
                payload, raw_bytes, "https://chatgpt.com/backend-api/codex/responses", "mitm_http",
                cfg=cfg, store=FrozenPrefixStore(), tracker=ToolCallTracker(), shadow=shadow,
                session_id="cache-test",
            )
            self.assertIsNotNone(out)
            self.assertTrue(stats.get("rewritten"))

    def test_request_id_pairs_usage_without_session_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(ledger_path=root / "ledger.jsonl", cache_dir=root / "cache")
            flow = object()
            request_id = _remember_request(flow)
            _handle_responses_request_payload(
                {"input": [{"type": "message", "role": "user", "content": []}]}, 100,
                "https://chatgpt.com/backend-api/codex/responses", "mitm_http",
                cfg=cfg, shadow=SessionShadowStore(), request_id=request_id,
            )
            _record_usage_from_event(
                {"type": "response.completed", "response": {"usage": {"input_tokens": 120, "output_tokens": 5}}},
                "https://chatgpt.com/backend-api/codex/responses", "mitm_usage",
                cfg=cfg, shadow=SessionShadowStore(), request_id=_completed_request(flow),
            )
            rows = [json.loads(line) for line in cfg.ledger_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row["request_id"] for row in rows], [request_id, request_id])
            self.assertEqual(rows[-1]["prompt_tokens"], 120)

    def test_delta_file_threshold_protects_medium_files_from_truncation(self) -> None:
        medium_file = "\n".join(f"def fn_{i}():\n    return {i}" for i in range(160))
        self.assertGreater(len(medium_file), 3500)
        self.assertLess(len(medium_file), 7500)

        payload = {
            "previous_response_id": "resp_1",
            "input": [
                {"type": "function_call", "call_id": "call_read", "name": "read_file", "arguments": '{"path":"src/mod.py"}'},
                {"type": "function_call_output", "call_id": "call_read", "output": medium_file},
            ],
        }
        new_payload, stats = summarize_delta_payload(payload)
        self.assertFalse(stats["rewritten"])
        self.assertEqual(new_payload["input"][1]["output"], medium_file)

    def test_tracker_enables_safe_parallel_delta_condensing_even_with_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(ledger_path=Path(tmp) / "ledger.jsonl", rewrite_cached_history=False)
            tracker = ToolCallTracker()
            tracker.record_from_response_event(
                {
                    "type": "response.completed",
                    "response": {
                        "output": [
                            {"type": "function_call", "call_id": "call_p1", "name": "Bash", "arguments": '{"command":"pytest"}'},
                            {"type": "function_call", "call_id": "call_p2", "name": "Bash", "arguments": '{"command":"docker logs app"}'},
                        ]
                    },
                }
            )
            parallel_delta = {
                "previous_response_id": "resp_prev",
                "input": [
                    {"type": "function_call_output", "call_id": "call_p1", "output": "\n".join(f"2026-12-01 INFO step {i}" for i in range(180))},
                    {"type": "function_call_output", "call_id": "call_p2", "output": "\n".join(f"2026-12-01 INFO job {i}" for i in range(180))},
                ],
            }
            new_payload, stats = _handle_responses_request_payload(
                parallel_delta, 10000, "https://api.openai.com/v1/responses", "mitm_http", cfg=cfg, tracker=tracker
            )
            self.assertTrue(stats["rewritten"])
            assert new_payload is not None
            self.assertLess(len(new_payload["input"][0]["output"]), 2500)
            self.assertLess(len(new_payload["input"][1]["output"]), 2500)

    def test_periodic_auto_compact_preserves_cache_then_breaks_once_at_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = FrozenPrefixStore(path=Path(tmp) / "prefixes.json")
            base_items = [
                {"type": "message", "role": "system", "content": [{"type": "input_text", "text": "System instructions."}]},
            ]
            for i in range(18):
                base_items.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"Task step {i}"}]})
                base_items.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"Done step {i}"}]})

            # 37 items (< 40 items and < 140k chars): should NOT trigger auto_compacted
            out_pre, stats_pre = compact_full_history_payload(
                {"input": list(base_items)},
                store=store,
                min_items=40,
                min_chars=140_000,
                tail_keep=8,
            )
            self.assertFalse(stats_pre["auto_compacted"])
            self.assertFalse(stats_pre["rewritten"])

            # Cross 40 items (41 items total) with a function_call + output in the tail boundary
            epoch1_items = list(base_items) + [
                {"type": "reasoning", "id": "rs_tail", "summary": []},
                {"type": "function_call", "call_id": "call_tail", "name": "Bash", "arguments": '{"command":"pytest"}'},
                {"type": "function_call_output", "call_id": "call_tail", "output": "12 passed"},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continue to final check"}]},
            ]
            out_1, stats_1 = compact_full_history_payload(
                {"input": epoch1_items},
                store=store,
                min_items=40,
                min_chars=140_000,
                tail_keep=3,
            )
            self.assertTrue(stats_1["rewritten"])
            self.assertTrue(stats_1["auto_compacted"])
            self.assertEqual(out_1["input"][0]["role"], "system")
            self.assertIn("[FROSTBYTE_AUTO_COMPACT", out_1["input"][1]["content"][0]["text"])
            # Reasoning + function_call + function_call_output stayed together in tail
            tail_types = [it.get("type") for it in out_1["input"][2:]]
            self.assertIn("reasoning", tail_types)
            self.assertIn("function_call", tail_types)
            self.assertIn("function_call_output", tail_types)
            self.assertLess(len(out_1["input"]), len(epoch1_items) // 2)

            # Next turn appends 2 items: prefix stays byte-identical (no 2nd auto-compact)
            turn_next = list(epoch1_items) + [
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checked."}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Next task"}]},
            ]
            out_next, stats_next = compact_full_history_payload(
                {"input": turn_next},
                store=store,
                min_items=40,
                min_chars=140_000,
                tail_keep=3,
            )
            self.assertTrue(stats_next["rewritten"])
            self.assertFalse(stats_next["auto_compacted"])
            self.assertEqual(out_next["input"][:2], out_1["input"][:2])

            # Second epoch triggers once active suffix grows to >= 40 items again
            turn_epoch2 = list(turn_next)
            for j in range(20):
                turn_epoch2.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"Phase 2 ask {j}"}]})
                turn_epoch2.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"Phase 2 ans {j}"}]})
            out_2, stats_2 = compact_full_history_payload(
                {"input": turn_epoch2},
                store=store,
                min_items=40,
                min_chars=140_000,
                tail_keep=6,
            )
            self.assertTrue(stats_2["auto_compacted"])
            self.assertLess(len(out_2["input"]), 12)

    def test_auto_compact_preserves_additional_tools_developer_and_compaction_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "prefixes.json"
            store = FrozenPrefixStore(path=cache_path)
            add_tools = {
                "type": "additional_tools",
                "id": "at_1",
                "role": "developer",
                "tools": [{"type": "namespace", "name": "functions", "tools": [{"type": "custom", "name": "exec"}]}],
            }
            dev_sys = {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "You are Codex. " + ("instruction " * 300)}],
            }
            agents_msg = {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n\n<INSTRUCTIONS>rules</INSTRUCTIONS>"}],
            }
            comp_item = {"type": "compaction", "id": "cmp_1", "encrypted_content": "ENC_COMPACT"}
            config_item = {"type": "configuration_update", "id": "cfg_1", "settings": {"mode": "auto"}}
            mid_tools_dev = {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "<tools>\nAdded deferred tool namespaces: sqz_read_file\n</tools>"}],
            }

            self.assertIs(_condense_item(add_tools), add_tools)
            self.assertIs(_condense_item(dev_sys), dev_sys)
            self.assertIs(_condense_item(comp_item), comp_item)
            self.assertIs(_condense_item(config_item), config_item)

            items: list[dict[str, object]] = [add_tools, dev_sys, agents_msg]
            for i in range(10):
                items.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"Turn {i} ask"}]})
                items.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"Turn {i} answer"}]})
            items.extend([comp_item, config_item, mid_tools_dev])
            for i in range(10, 22):
                items.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"Turn {i} ask"}]})
                items.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"Turn {i} answer"}]})

            out, stats = compact_full_history_payload(
                {"input": items},
                store=store,
                min_items=40,
                min_chars=140_000,
                tail_keep=6,
            )
            self.assertTrue(stats["rewritten"])
            self.assertTrue(stats["auto_compacted"])
            result_items = out["input"]
            self.assertIn(add_tools, result_items)
            self.assertIn(dev_sys, result_items)
            self.assertIn(agents_msg, result_items)
            self.assertIn(comp_item, result_items)
            self.assertIn(config_item, result_items)
            self.assertIn(mid_tools_dev, result_items)
            self.assertTrue(
                any(
                    isinstance(it, dict)
                    and it.get("type") == "message"
                    and it.get("role") == "user"
                    and "[FROSTBYTE_AUTO_COMPACT" in str(it.get("content"))
                    for it in result_items
                )
            )
            self.assertLess(len(result_items), len(items) // 2)
            self.assertTrue(any(key.endswith(":epoch2") for key, _ in json.loads(cache_path.read_text())["entries"]))

            store = FrozenPrefixStore(path=cache_path)

            continued_items = items + [
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continue with tools"}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Tools available"}]},
            ]
            continued_out, continued_stats = compact_full_history_payload(
                {"input": continued_items, "previous_response_id": "resp_prior"},
                store=store,
                min_items=40,
                min_chars=140_000,
                tail_keep=6,
            )
            self.assertTrue(continued_stats["rewritten"])
            self.assertEqual(continued_out["previous_response_id"], "resp_prior")
            protected = [add_tools, dev_sys, agents_msg, comp_item, config_item, mid_tools_dev]
            self.assertEqual(
                [item for item in continued_out["input"] if item in protected],
                protected,
            )


class TestRereadTelemetry(unittest.TestCase):
    def test_handoff_and_experiments_count_rereads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sess = root / "rollout-reread.jsonl"
            records = [
                {"type": "session_meta", "payload": {"id": "sess-rr", "cwd": tmp}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "read_file", "arguments": '{"path":"src/auth.py"}'}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "Bash", "arguments": '{"command":"cat src/auth.py"}'}},
                {"type": "response_item", "payload": {"type": "function_call", "name": "read_file", "arguments": '{"path":"src/db.py"}'}},
                {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 500, "output_tokens": 100, "total_tokens": 1100}}}},
            ]
            sess.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            tel = read_session_telemetry(sess)
            self.assertEqual(tel["reread_count"], 1)
            self.assertEqual(tel["reread_targets"], ["src/auth.py"])

            ledger = root / "ledger.jsonl"
            entry = record_experiment(ledger, label="baseline", session_path=sess)
            self.assertEqual(entry["reread_count"], 1)
            summary = summarize_experiments(ledger)
            self.assertEqual(summary["groups"]["baseline"]["avg_reread_count"], 1.0)


class TestAutoSessionRollover(unittest.TestCase):
    def test_auto_rollover_rotates_session_with_summary_and_keeps_new_sid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                ledger_path=root / "ledger.jsonl",
                cache_dir=root / "cache",
                auto_rollover_enabled=True,
                auto_rollover_token_limit=50_000,
                auto_rollover_tail_keep=2,
            )
            store = FrozenPrefixStore()
            tracker = ToolCallTracker()
            shadow = SessionShadowStore()

            turn1 = {
                "model": "gpt-5.4",
                "prompt_cache_key": "sess-1",
                "instructions": "You are Codex.",
                "tools": [{"type": "function", "name": "read_file"}],
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Inspect auth.py"}]},
                ],
            }
            out1, st1 = _handle_responses_request_payload(
                turn1, 200, "https://chatgpt.com/backend-api/codex/responses", "mitm_http",
                cfg=cfg, store=store, tracker=tracker, shadow=shadow, session_id="sess-1",
            )
            self.assertIsNone(out1)
            self.assertFalse(st1["rewritten"])

            _record_usage_from_event(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_1",
                        "model": "gpt-5.4",
                        "usage": {"input_tokens": 55_000, "input_tokens_details": {"cached_tokens": 10_000}, "output_tokens": 200},
                        "output": [
                            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking file."}]},
                            {"type": "function_call", "call_id": "call_1", "name": "read_file", "arguments": '{"path":"auth.py"}'},
                        ],
                    },
                },
                "https://chatgpt.com/backend-api/codex/responses",
                "mitm_usage",
                cfg=cfg,
                shadow=shadow,
                session_id="sess-1",
            )

            # Next delta turn triggers rollover because last_input_tokens (55_000) >= 50_000
            turn2 = {
                "model": "gpt-5.4",
                "prompt_cache_key": "sess-1",
                "previous_response_id": "resp_1",
                "input": [
                    {"type": "function_call_output", "call_id": "call_1", "output": "def login(): return True"},
                ],
            }
            out2, st2 = _handle_responses_request_payload(
                turn2, 150, "https://chatgpt.com/backend-api/codex/responses", "mitm_http",
                cfg=cfg, store=store, tracker=tracker, shadow=shadow, session_id="sess-1",
            )
            self.assertIsNotNone(out2)
            assert out2 is not None
            self.assertTrue(st2.get("rolled_over"))
            self.assertEqual(st2.get("new_session_id"), "sess-1-fb1")
            self.assertNotIn("previous_response_id", out2)
            self.assertEqual(out2.get("prompt_cache_key"), "sess-1-fb1")
            self.assertEqual(out2.get("instructions"), "You are Codex.")
            self.assertEqual(out2.get("tools"), [{"type": "function", "name": "read_file"}])
            # Digest message + function_call + function_call_output kept safely
            joined = json.dumps(out2["input"])
            self.assertIn("[FROSTBYTE_AUTO_COMPACT", joined)
            self.assertIn("call_1", joined)

            # Subsequent delta turn from client still sending sess-1 gets routed to sess-1-fb1
            turn3 = {
                "model": "gpt-5.4",
                "prompt_cache_key": "sess-1",
                "previous_response_id": "resp_2",
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
                ],
            }
            out3, st3 = _handle_responses_request_payload(
                turn3, 100, "https://chatgpt.com/backend-api/codex/responses", "mitm_http",
                cfg=cfg, store=store, tracker=tracker, shadow=shadow, session_id="sess-1",
            )
            self.assertIsNotNone(out3)
            assert out3 is not None
            self.assertEqual(out3.get("prompt_cache_key"), "sess-1-fb1")
            self.assertEqual(out3.get("previous_response_id"), "resp_2")

    def test_rollover_pins_primary_goal_files_and_measures_post_rollover_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                ledger_path=root / "ledger.jsonl",
                cache_dir=root / "cache",
                auto_rollover_enabled=True,
                auto_rollover_token_limit=50_000,
                auto_rollover_tail_keep=1,
            )
            store = FrozenPrefixStore()
            tracker = ToolCallTracker()
            shadow = SessionShadowStore()

            turn1 = {
                "model": "gpt-5.4",
                "prompt_cache_key": "sess-pin",
                "instructions": "You are Codex.",
                "tools": [{"type": "function", "name": "read_file"}, {"type": "function", "name": "edit_file"}],
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Primary task: fix login bug"}]},
                    {"type": "function_call", "call_id": "c_read", "name": "read_file", "arguments": '{"path":"src/auth.py"}'},
                    {"type": "function_call_output", "call_id": "c_read", "output": "def login(): pass"},
                    {"type": "function_call", "call_id": "c_edit", "name": "edit_file", "arguments": '{"path":"src/session.py"}'},
                    {"type": "function_call_output", "call_id": "c_edit", "output": "ok"},
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Updated session.py"}]},
                ],
            }
            _handle_responses_request_payload(
                turn1, 400, "https://chatgpt.com/backend-api/codex/responses", "mitm_http",
                cfg=cfg, store=store, tracker=tracker, shadow=shadow, session_id="sess-pin",
            )
            _record_usage_from_event(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_p1",
                        "model": "gpt-5.4",
                        "usage": {"input_tokens": 60_000, "output_tokens": 120},
                        "output": [],
                    },
                },
                "https://chatgpt.com/backend-api/codex/responses",
                "mitm_usage",
                cfg=cfg,
                shadow=shadow,
                session_id="sess-pin",
            )

            turn2 = {
                "model": "gpt-5.4",
                "prompt_cache_key": "sess-pin",
                "previous_response_id": "resp_p1",
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Now verify tests"}]},
                ],
            }
            out2, st2 = _handle_responses_request_payload(
                turn2, 120, "https://chatgpt.com/backend-api/codex/responses", "mitm_http",
                cfg=cfg, store=store, tracker=tracker, shadow=shadow, session_id="sess-pin",
            )
            self.assertIsNotNone(out2)
            assert out2 is not None
            self.assertTrue(st2.get("rolled_over"))
            joined = json.dumps(out2["input"])
            self.assertIn("Primary goal:", joined)
            self.assertIn("Primary task: fix login bug", joined)
            self.assertIn("Modified files:", joined)
            self.assertIn("src/session.py", joined)
            self.assertIn("Inspected files:", joined)
            self.assertIn("src/auth.py", joined)

            # Post-rollover response records token reduction and repeated tool call count
            _record_usage_from_event(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_p2",
                        "model": "gpt-5.4",
                        "usage": {"input_tokens": 12_000, "output_tokens": 80},
                        "output": [
                            {"type": "function_call", "call_id": "c_repeat", "name": "read_file", "arguments": '{"path":"src/auth.py"}'},
                        ],
                    },
                },
                "https://chatgpt.com/backend-api/codex/responses",
                "mitm_usage",
                cfg=cfg,
                shadow=shadow,
                session_id="sess-pin",
            )
            ledger_rows = [json.loads(ln) for ln in (root / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            measured = [r for r in ledger_rows if r.get("status") == "rollover-measured"]
            self.assertEqual(len(measured), 1)
            self.assertEqual(measured[0]["source"], "mitm_rollover")
            self.assertEqual(measured[0]["prompt_tokens"], 12_000)
            self.assertIn("saved=80.0%", measured[0]["strategy"])
            self.assertIn("repeat=1", measured[0]["strategy"])

    def test_ws_full_history_reset_with_previous_response_id_compacts_and_strips_prev_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                ledger_path=root / "ledger.jsonl",
                cache_dir=root / "cache",
                auto_rollover_enabled=False,
                auto_compact_enabled=True,
                auto_compact_min_items=10,
                auto_compact_min_chars=1_000,
                auto_compact_tail_keep=2,
            )
            store = FrozenPrefixStore()
            tracker = ToolCallTracker()
            shadow = SessionShadowStore()

            # Prime shadow store with instructions/tools
            prime = {
                "model": "gpt-5.4",
                "prompt_cache_key": "sess-reset",
                "instructions": "You are Codex.",
                "tools": [{"type": "function", "name": "read_file"}],
                "input": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Start"}]},
                ],
            }
            _handle_responses_request_payload(
                prime, 200, "https://chatgpt.com/backend-api/codex/responses", "mitm_ws",
                cfg=cfg, store=store, tracker=tracker, shadow=shadow, session_id="sess-reset",
            )
            reply = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Ready"}]}
            shadow.record_response("sess-reset", {"output": [reply]})

            # Simulate WS reset sending full history even though previous_response_id is set
            items = [prime["input"][0], reply]
            for i in range(6):
                items.append({"type": "function_call", "call_id": f"c_{i}", "name": "read_file", "arguments": f'{{"path":"f_{i}.py"}}'})
                items.append({"type": "function_call_output", "call_id": f"c_{i}", "output": ("line\n" * 60) + f"end_{i}"})
            items.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Summarize"}]})

            raw_payload = {
                "model": "gpt-5.4",
                "prompt_cache_key": "sess-reset",
                "previous_response_id": "resp_old",
                "input": items,
            }
            raw_bytes = len(json.dumps(raw_payload).encode("utf-8"))
            out, stats = _handle_responses_request_payload(
                raw_payload, raw_bytes, "https://chatgpt.com/backend-api/codex/responses", "mitm_ws",
                cfg=cfg, store=store, tracker=tracker, shadow=shadow, session_id="sess-reset",
            )
            self.assertIsNotNone(out)
            assert out is not None
            self.assertTrue(stats.get("rewritten"))
            self.assertNotIn("previous_response_id", out)
            self.assertEqual(out.get("instructions"), "You are Codex.")
            self.assertEqual(out.get("tools"), [{"type": "function", "name": "read_file"}])
            self.assertLess(len(out["input"]), len(items))
            ledger_rows = [json.loads(ln) for ln in (root / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(ledger_rows[-1]["status"], "ws-reset-compacted")

    def test_delta_only_large_output_keeps_previous_response_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                ledger_path=root / "ledger.jsonl",
                cache_dir=root / "cache",
                auto_rollover_enabled=False,
            )
            shadow = SessionShadowStore()
            prime = {
                "model": "gpt-5.4",
                "prompt_cache_key": "sess-delta",
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Start"}]}],
            }
            shadow.record_request("sess-delta", prime)
            shadow.record_response("sess-delta", {
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Ready"}]}],
            })
            payload = {
                "model": "gpt-5.4",
                "prompt_cache_key": "sess-delta",
                "previous_response_id": "resp_old",
                "input": [{"type": "function_call_output", "call_id": "call_old", "output": "x" * 150_000}],
            }
            raw_bytes = len(json.dumps(payload).encode("utf-8"))
            out, stats = _handle_responses_request_payload(
                payload, raw_bytes, "https://chatgpt.com/backend-api/codex/responses", "mitm_ws",
                cfg=cfg, store=FrozenPrefixStore(), tracker=ToolCallTracker(),
                shadow=shadow, session_id="sess-delta",
            )
            self.assertIsNotNone(out)
            assert out is not None
            self.assertTrue(stats.get("rewritten"))
            self.assertEqual(out["previous_response_id"], "resp_old")
            self.assertEqual(out["input"][0]["call_id"], "call_old")


if __name__ == "__main__":
    unittest.main()
