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
    filter_diff_output,
    filter_file_output,
    filter_log_output,
    filter_search_output,
)
from codex_frostbyte.experiments import record_experiment, summarize_experiments
from codex_frostbyte.handoff import read_session_telemetry
from codex_frostbyte.mitm_addon import _handle_responses_request_payload
from codex_frostbyte.responses_summarizer import (
    FrozenPrefixStore,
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


class TestTrackerDeltaAndAutoCompact(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
