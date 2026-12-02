"""Unit tests for CodexFrostByte."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import socket
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codex_frostbyte import mitm_addon
from codex_frostbyte.cli import _cmd_doctor, _cmd_status
from codex_frostbyte.condenser import condense
from codex_frostbyte.config import Config
from codex_frostbyte.dashboard import collect_metrics, collect_stats, make_handler
from codex_frostbyte.hook import handle_hook_stdin
from codex_frostbyte.installer import hook_review_recorded, install_codex, uninstall_codex
from codex_frostbyte.ledger import record_saving
from codex_frostbyte.responses_summarizer import (
    FrozenPrefixStore,
    summarize_delta_payload,
    summarize_responses_payload,
)
from codex_frostbyte.runner import decode_command_b64, exec_condensed
from codex_frostbyte.supervisor import MITM_ALLOW_HOSTS_REGEX, cert_sha1_thumbprint, default_mitm_confdir


class TestPromptCacheKey(unittest.TestCase):
    def test_stable_key_reuses_model_partition_without_mutating_payload(self) -> None:
        cfg = Config(stable_prompt_cache_key=True)
        first = {"model": "gpt-test", "prompt_cache_key": "session-one", "input": []}
        second = {"model": "gpt-test", "prompt_cache_key": "session-two", "input": []}
        first_out = mitm_addon._with_stable_prompt_cache_key(first, cfg)
        second_out = mitm_addon._with_stable_prompt_cache_key(second, cfg)
        self.assertEqual(first_out["prompt_cache_key"], second_out["prompt_cache_key"])
        self.assertEqual(first["prompt_cache_key"], "session-one")
        self.assertIsNone(mitm_addon._with_stable_prompt_cache_key(first, Config()))
        self.assertIsNone(mitm_addon._with_stable_prompt_cache_key({"model": "gpt-test"}, cfg))
        self.assertNotEqual(
            first_out["prompt_cache_key"],
            mitm_addon._with_stable_prompt_cache_key(
                {"model": "other-model", "prompt_cache_key": "session-one"}, cfg
            )["prompt_cache_key"],
        )

    def test_stable_key_config_is_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "frostbyte"
            base.mkdir()
            (base / "config.toml").write_text(
                "[cache]\nstable_prompt_cache_key = true\n", encoding="utf-8"
            )
            with patch.dict("os.environ", {"CODEX_HOME": tmp}, clear=True):
                self.assertTrue(Config.from_env().stable_prompt_cache_key)
            with patch.dict(
                "os.environ", {"CODEX_HOME": tmp, "FROSTBYTE_STABLE_PROMPT_CACHE_KEY": "0"}, clear=True
            ):
                self.assertFalse(Config.from_env().stable_prompt_cache_key)


class TestHook(unittest.TestCase):
    def test_rewrites_bash_command_with_updated_input(self) -> None:
        payload = {
            "session_id": "thr_abc123",
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "git status"},
        }
        out = handle_hook_stdin("\ufeff" + json.dumps(payload))
        data = json.loads(out)
        hso = data["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "allow")
        rewritten = hso["updatedInput"]["command"]
        self.assertIn(" exec --sid thr_abc123 --b64 ", rewritten)
        b64_part = rewritten.split("--b64 ", 1)[1]
        self.assertEqual(decode_command_b64(b64_part), "git status")

    def test_skips_non_bash_and_interactive(self) -> None:
        for payload in [
            {"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"patch": "..."}},
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "vim foo.py"}},
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "codex-frostbyte stats"}},
        ]:
            self.assertEqual(handle_hook_stdin(json.dumps(payload)), "")


class TestInstaller(unittest.TestCase):
    def test_install_and_uninstall_preserves_existing_and_migrates_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "hooks.json").write_text(
                json.dumps(
                    {
                        "hooks": {
                            "PreToolUse": [
                                {"matcher": "apply_patch", "hooks": [{"type": "command", "command": "echo ok"}]}
                            ],
                            "SessionStart": [
                                {"matcher": "*", "hooks": [{"type": "command", "command": "echo start"}]}
                            ],
                        },
                        "PreToolUse": [
                            {
                                "matcher": "^Bash$",
                                "hooks": [{"type": "command", "command": "python -m codex_frostbyte hook"}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (home / "config.toml").write_text('model = "gpt-5.2"\n', encoding="utf-8")
            (home / "AGENTS.md").write_text("# My Rules\n", encoding="utf-8")

            install_codex(home)
            hooks = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
            self.assertNotIn("PreToolUse", hooks)
            self.assertEqual(len(hooks["hooks"]["PreToolUse"]), 2)
            self.assertEqual(len(hooks["hooks"]["SessionStart"]), 1)
            toml_text = (home / "config.toml").read_text(encoding="utf-8")
            self.assertIn("[features]", toml_text)
            self.assertIn("hooks = true", toml_text)
            self.assertIn('model = "gpt-5.2"', toml_text)
            agents = (home / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("CODEX-FROSTBYTE:START", agents)
            self.assertIn("# My Rules", agents)
            self.assertFalse(hook_review_recorded(home))
            with (home / "config.toml").open("a", encoding="utf-8") as fh:
                fh.write(f"\n[hooks.state.'{home / 'hooks.json'}:pre_tool_use:1:0']\ntrusted_hash = 'sha256:test'\n")
            self.assertTrue(hook_review_recorded(home))

            uninstall_codex(home)
            hooks_after = json.loads((home / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(len(hooks_after["hooks"]["PreToolUse"]), 1)
            self.assertEqual(len(hooks_after["hooks"]["SessionStart"]), 1)
            agents_after = (home / "AGENTS.md").read_text(encoding="utf-8")
            self.assertNotIn("CODEX-FROSTBYTE:START", agents_after)
            self.assertIn("# My Rules", agents_after)


class TestResponsesSummarizer(unittest.TestCase):
    def test_delta_batch_condenses_old_tool_outputs_only(self) -> None:
        output = "\n".join(f"log row {i}: ok" for i in range(200))
        items = [
            {"type": "function_call_output", "call_id": f"call_{i}", "output": output}
            for i in range(22)
        ]
        payload = {"previous_response_id": "resp_123", "input": items}
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            rewritten, stats = mitm_addon._handle_responses_request_payload(
                payload,
                len(json.dumps(payload).encode("utf-8")),
                "wss://chatgpt.com/backend-api/codex/responses",
                "mitm_ws",
                cfg=Config(ledger_path=ledger, rewrite_cached_history=True),
                store=FrozenPrefixStore(),
            )
            self.assertTrue(stats["rewritten"])
            self.assertIsNotNone(rewritten)
            self.assertEqual(payload["input"], items)
            self.assertLess(len(rewritten["input"][0]["output"]), len(output))
            self.assertLess(len(rewritten["input"][-1]["output"]), len(output))
            self.assertIn('"status": "delta-batch-condensed"', ledger.read_text(encoding="utf-8"))

    def test_opt_out_keeps_multi_item_history_and_full_history_unchanged(self) -> None:
        output = "\n".join(f"log row {i}: ok" for i in range(200))
        items = [
            {"type": "function_call_output", "call_id": f"call_{i}", "output": output}
            for i in range(22)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(ledger_path=Path(tmp) / "ledger.jsonl", rewrite_cached_history=False)
            for previous_id in ("resp_123", None):
                payload = {"previous_response_id": previous_id, "input": items}
                rewritten, stats = mitm_addon._handle_responses_request_payload(
                    payload,
                    len(json.dumps(payload).encode("utf-8")),
                    "wss://chatgpt.com/backend-api/codex/responses",
                    "mitm_ws",
                    cfg=cfg,
                    store=FrozenPrefixStore(),
                )
                self.assertIsNone(rewritten)
                self.assertFalse(stats["rewritten"])

    def test_rewrite_cached_history_config_is_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "frostbyte"
            base.mkdir()
            (base / "config.toml").write_text(
                "[compaction]\nrewrite_cached_history = false\n", encoding="utf-8"
            )
            with patch.dict("os.environ", {"CODEX_HOME": tmp}, clear=True):
                self.assertFalse(Config.from_env().rewrite_cached_history)
            with patch.dict(
                "os.environ", {"CODEX_HOME": tmp, "FROSTBYTE_REWRITE_CACHED_HISTORY": "1"}, clear=True
            ):
                self.assertTrue(Config.from_env().rewrite_cached_history)
            (base / "config.toml").unlink()
            with patch.dict("os.environ", {"CODEX_HOME": tmp}, clear=True):
                self.assertTrue(Config.from_env().rewrite_cached_history)

    def test_frozen_prefix_persists_and_separates_rewrite_modes(self) -> None:
        output = "\n".join(f"INFO item={i}: ok" for i in range(200))
        items = [
            {"type": "message", "role": "user", "content": "user request " + "x" * 1000},
            *({"type": "function_call_output", "call_id": f"c{i}", "output": output} for i in range(24)),
        ]
        payload = {"input": items}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prefixes.json"
            store = FrozenPrefixStore(path=path)
            tool_only, stats = summarize_responses_payload(payload, store=store, tool_outputs_only=True)
            self.assertTrue(stats["rewritten"])
            self.assertEqual(tool_only["input"][0], items[0])
            self.assertTrue(path.exists())
            restored, _ = summarize_responses_payload(
                payload, store=FrozenPrefixStore(path=path), tool_outputs_only=True
            )
            self.assertEqual(restored, tool_only)
            full, _ = summarize_responses_payload(payload, store=FrozenPrefixStore(path=path))
            self.assertNotEqual(full["input"][0], items[0])

    def test_preserves_reasoning_and_function_call_and_freezes_prefix(self) -> None:
        big_out = "\n".join(f"line {i}: ok" for i in range(200))
        items = []
        for i in range(22):
            items.append({"type": "reasoning", "id": f"rs_{i}", "encrypted_content": "ENC"})
            items.append({"type": "function_call", "call_id": f"call_{i}", "name": "Bash", "arguments": '{"command":"ls"}'})
            items.append({"type": "function_call_output", "call_id": f"call_{i}", "output": big_out})

        store = FrozenPrefixStore()
        p1, s1 = summarize_responses_payload({"input": items}, store=store, min_items=10, min_chars=1000)
        self.assertTrue(s1["rewritten"])
        self.assertGreater(s1["saved_chars"], 0)
        self.assertEqual(p1["input"][0]["encrypted_content"], "ENC")
        self.assertEqual(p1["input"][1]["call_id"], "call_0")
        self.assertLess(len(p1["input"][2]["output"]), len(big_out))

        # Append one more turn; frozen prefix must remain byte-identical
        items2 = items + [{"type": "message", "role": "user", "content": "next"}]
        p2, _ = summarize_responses_payload({"input": items2}, store=store, min_items=10, min_chars=1000)
        k = s1["frozen_k"]
        self.assertEqual(p1["input"][:k], p2["input"][:k])

    def test_preserves_custom_tool_call_and_condenses_list_output(self) -> None:
        big_out = "\n".join(f"log row {i}: ok" for i in range(180))
        items = []
        for i in range(20):
            items.append({"type": "custom_tool_call", "call_id": f"c_{i}", "name": "shell", "input": "dir"})
            items.append(
                {
                    "type": "custom_tool_call_output",
                    "call_id": f"c_{i}",
                    "output": [
                        {"type": "input_text", "text": "Script completed\n"},
                        {"type": "input_text", "text": big_out},
                    ],
                }
            )
        p1, s1 = summarize_responses_payload({"input": items}, store=FrozenPrefixStore(), min_items=10, min_chars=1000)
        self.assertTrue(s1["rewritten"])
        self.assertEqual(p1["input"][0]["input"], "dir")
        out_parts = p1["input"][1]["output"]
        self.assertIsInstance(out_parts, list)
        self.assertEqual(out_parts[0]["type"], "input_text")
        self.assertLess(len(out_parts[1]["text"]), len(big_out))

    def test_summarize_delta_payload_condenses_large_tool_output_only(self) -> None:
        big_out = "\n".join(f"delta line {i}: detail ok" for i in range(400))
        small_out = "short output"
        payload = {
            "previous_response_id": "resp_123",
            "input": [
                {"type": "message", "role": "user", "content": "x" * 5000},
                {"type": "function_call_output", "call_id": "c_big", "output": big_out},
                {"type": "function_call_output", "call_id": "c_small", "output": small_out},
            ],
        }
        out, stats = summarize_delta_payload(payload)
        self.assertTrue(stats["rewritten"])
        self.assertGreater(stats["saved_chars"], 0)
        self.assertEqual(out["input"][0]["content"], "x" * 5000)
        self.assertLessEqual(len(out["input"][1]["output"]), 2400)
        self.assertEqual(out["input"][2]["output"], small_out)

    def test_delta_json_output_stays_valid_and_preserves_metadata(self) -> None:
        tool_result = json.dumps({
            "content": [{"type": "text", "text": "\n".join(f"build line {i}: ok" for i in range(500))}],
            "isError": False,
            "structuredContent": {"exit_code": 0, "session_id": 42},
        })
        payload = {"previous_response_id": "resp_123", "input": [
            {"type": "custom_tool_call_output", "call_id": "c_json", "output": tool_result},
        ]}
        out, stats = summarize_delta_payload(payload)
        self.assertTrue(stats["rewritten"])
        condensed = out["input"][0]["output"]
        self.assertLessEqual(len(condensed), 2000)
        parsed = json.loads(condensed)
        self.assertEqual(parsed["structuredContent"], {"exit_code": 0, "session_id": 42})
        self.assertIs(parsed["isError"], False)
        self.assertEqual(out["input"][0]["call_id"], "c_json")

    def test_delta_json_without_text_is_not_broken(self) -> None:
        tool_result = json.dumps({"data": list(range(3000)), "isError": False})
        payload = {"previous_response_id": "resp_123", "input": [
            {"type": "custom_tool_call_output", "call_id": "c_data", "output": tool_result},
        ]}
        out, stats = summarize_delta_payload(payload)
        self.assertFalse(stats["rewritten"])
        self.assertEqual(out["input"][0]["output"], tool_result)

    def test_delta_moderate_output_is_condensed(self) -> None:
        tool_result = "\n".join(f"status line {i}: ok" for i in range(170))
        self.assertGreater(len(tool_result), 3000)
        self.assertLess(len(tool_result), 4000)
        payload = {"previous_response_id": "resp_123", "input": [
            {"type": "custom_tool_call_output", "call_id": "c_mid", "output": tool_result},
        ]}
        out, stats = summarize_delta_payload(payload)
        self.assertTrue(stats["rewritten"])
        self.assertLessEqual(len(out["input"][0]["output"]), 2000)


class TestCondenser(unittest.TestCase):
    def test_condenses_ansi_and_long_output(self) -> None:
        raw = "\n".join(f"\x1b[32mline {i}\x1b[0m" for i in range(150))
        res = condense(raw, max_bytes=2000)
        self.assertNotIn("\x1b[", res.text)
        self.assertLess(len(res.text), len(raw))

    def test_runner_prints_one_header_and_records_actual_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(ledger_path=Path(tmp) / "ledger.jsonl", cache_enabled=False, max_bytes=1000)
            output = io.StringIO()
            with patch("codex_frostbyte.runner._run_shell", return_value=(0, "noise\n" * 2000, "")):
                with redirect_stdout(output):
                    self.assertEqual(exec_condensed("probe", config=cfg), 0)
            printed = output.getvalue()
            self.assertEqual(printed.count("[frostbyte: condensed"), 1)
            event = json.loads(cfg.ledger_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(event["condensed_bytes"], len(printed.encode("utf-8")))


class TestDashboardDoctorSupervisor(unittest.TestCase):
    def test_dashboard_serves_shared_layout_and_metrics_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(ledger_path=Path(tmp) / "ledger.jsonl")
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, mitm_port=59999))
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                with urlopen(base + "/api/metrics", timeout=3) as response:
                    metrics = json.load(response)
                self.assertIn("cli", metrics)
                self.assertIn("mitm", metrics)
                with urlopen(base + "/", timeout=3) as response:
                    html = response.read().decode("utf-8")
                self.assertIn("CodexFrostByte Monitor", html)
                self.assertIn('id="panel-output-usage"', html)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_collect_stats_splits_hook_and_mitm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            record_saving(ledger, source="hook", command="git status", original_bytes=400, condensed_bytes=100)
            record_saving(ledger, source="mitm_responses", command="/responses", original_bytes=800, condensed_bytes=200)
            cfg = Config(ledger_path=ledger)
            stats = collect_stats(cfg, mitm_port=59999)
            self.assertEqual(stats["events"], 2)
            self.assertEqual(stats["tokens_saved"], 225)
            self.assertEqual(stats["hook_tokens_saved"], 75)
            self.assertEqual(stats["mitm_tokens_saved"], 150)
            self.assertFalse(stats["mitm_online"])

            metrics = collect_metrics(cfg, mitm_port=59999)
            self.assertEqual(metrics["totals"]["est_tokens_saved"], 225)
            self.assertEqual(metrics["cli"]["summary"]["total_commands"], 1)
            self.assertEqual(metrics["mitm"]["requests"], 1)
            self.assertEqual(metrics["mitm"]["recent"][0]["status"], "passthrough")

    def test_usage_pairs_request_without_session_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            record_saving(ledger, source="mitm_responses", command="/responses",
                          original_bytes=800, condensed_bytes=200, rewritten=True,
                          status="auto-compacted", request_id="request-1")
            record_saving(ledger, source="mitm_usage", command="/responses",
                          original_bytes=0, condensed_bytes=0, prompt_tokens=100,
                          cached_tokens=80, output_tokens=10, request_id="request-1")
            metrics = collect_metrics(Config(ledger_path=ledger), mitm_port=59999)
            usage = metrics["mitm"]["output_usage"]
            self.assertEqual(usage["paired"]["responses"], 1)
            self.assertEqual(usage["paired"]["rewritten_uncached_tokens"], 20)
            self.assertEqual(usage["recent"][0]["request_status"], "auto-compacted")

    def test_doctor_passes_after_install_and_fails_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(_cmd_doctor(home), 1)
            install_codex(home)
            self.assertEqual(_cmd_doctor(home), 0)

    def test_status_reports_expected_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            install_codex(home)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = _cmd_status(home, ui_port=59998, mitm_port=59999)
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            for label in ("MITM Proxy", "Web Dashboard", "MITM CA Cert", "Codex Hooks", "Ledger Savings"):
                self.assertIn(label, out)
            self.assertIn("[OK]", out)
            self.assertIn("[OFFLINE]", out)

    def test_default_mitm_confdir_name(self) -> None:
        self.assertTrue(str(default_mitm_confdir()).endswith("mitm"))

    def test_cert_sha1_thumbprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pem_path = Path(tmp) / "test-ca.pem"
            raw_der = b"codex-frostbyte-dummy-cert-der"
            b64 = base64.b64encode(raw_der).decode("ascii")
            pem_path.write_text(
                f"-----BEGIN CERTIFICATE-----\n{b64}\n-----END CERTIFICATE-----\n",
                encoding="utf-8",
            )
            expected = hashlib.sha1(raw_der).hexdigest().lower()
            self.assertEqual(cert_sha1_thumbprint(pem_path), expected)
            self.assertIsNone(cert_sha1_thumbprint(Path(tmp) / "missing.pem"))

    def test_mitm_allow_hosts_regex(self) -> None:
        pat = re.compile(MITM_ALLOW_HOSTS_REGEX)
        for host in (
            "chatgpt.com:443",
            "ab.chatgpt.com:443",
            "api.openai.com:443",
            "codex-cloud-environments.chatgpt.com:443",
        ):
            self.assertIsNotNone(pat.search(host), host)
        for host in (
            "update.code.visualstudio.com:443",
            "marketplace.visualstudio.com:443",
            "github.com:443",
        ):
            self.assertIsNone(pat.search(host), host)

    def test_server_compaction_is_opt_in_and_preserves_delta(self) -> None:
        with patch.dict("os.environ", {"FROSTBYTE_SERVER_COMPACT_THRESHOLD": "80000"}):
            self.assertEqual(Config.from_env().server_compact_threshold, 80_000)
        payload = {
            "previous_response_id": "resp_prior",
            "input": [{"role": "user", "content": "Keep this new turn intact"}],
        }
        disabled = Config(server_compact_threshold=0)
        self.assertIsNone(mitm_addon._with_server_compaction(payload, disabled))
        enabled = Config(server_compact_threshold=80_000)
        updated = mitm_addon._with_server_compaction(payload, enabled)
        self.assertIsNotNone(updated)
        assert updated is not None
        self.assertEqual(updated["previous_response_id"], "resp_prior")
        self.assertEqual(updated["input"], payload["input"])
        self.assertEqual(
            updated["context_management"],
            [{"type": "compaction", "compact_threshold": 80_000}],
        )
        self.assertNotIn("context_management", payload)
        self.assertIsNone(mitm_addon._with_server_compaction(updated, enabled))
        self.assertIsNone(mitm_addon._with_server_compaction(payload, Config(server_compact_threshold=19_999)))
        self.assertIsNone(
            mitm_addon._with_server_compaction(
                payload,
                enabled,
                url="https://chatgpt.com/backend-api/codex/responses",
            )
        )
        self.assertIsNone(
            mitm_addon._with_server_compaction(
                payload, enabled, url="https://api.openai.com.evil.test/v1/responses"
            )
        )
        self.assertIsNotNone(
            mitm_addon._with_server_compaction(
                payload, enabled, url="https://api.openai.com/v1/responses"
            )
        )
        self.assertIsNone(
            mitm_addon._with_server_compaction(
                {**payload, "type": "response.append"},
                enabled,
                url="https://api.openai.com/v1/responses",
            )
        )

    def test_persistent_compaction_config_and_environment_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "frostbyte"
            base.mkdir()
            (base / "config.toml").write_text(
                "[compaction]\nserver_compact_threshold = 80000\n", encoding="utf-8"
            )
            with patch.dict("os.environ", {"CODEX_HOME": tmp}, clear=True):
                self.assertEqual(Config.from_env().server_compact_threshold, 80_000)
                with patch.dict("os.environ", {"FROSTBYTE_SERVER_COMPACT_THRESHOLD": "0"}):
                    self.assertEqual(Config.from_env().server_compact_threshold, 0)
            (base / "config.toml").write_text(
                "[compaction]\nserver_compact_threshold = 100\n", encoding="utf-8"
            )
            with patch.dict("os.environ", {"CODEX_HOME": tmp}, clear=True):
                with self.assertRaisesRegex(ValueError, "at least 20000"):
                    Config.from_env()

    def test_http_request_adds_compaction_only_to_responses_create(self) -> None:
        class _FakeRequest:
            method = "POST"

            def __init__(self, url: str, body: dict[str, object]) -> None:
                self.pretty_url = url
                self.url = url
                self.body = json.dumps(body)

            def get_text(self, strict: bool = False) -> str:
                return self.body

            def set_text(self, value: str) -> None:
                self.body = value

        class _FakeFlow:
            def __init__(self, req: _FakeRequest) -> None:
                self.request = req

        body: dict[str, object] = {
            "previous_response_id": "resp_prior",
            "input": [{"role": "user", "content": "Current request"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(ledger_path=Path(tmp) / "ledger.jsonl", server_compact_threshold=80_000)
            with patch.object(mitm_addon, "_CFG", cfg):
                create = _FakeRequest("https://api.openai.com/v1/responses", body)
                mitm_addon.request(_FakeFlow(create))
                updated = json.loads(create.body)
                self.assertEqual(updated["previous_response_id"], "resp_prior")
                self.assertEqual(updated["input"], body["input"])
                self.assertEqual(updated["context_management"][0]["compact_threshold"], 80_000)

                codex_lite = _FakeRequest("https://chatgpt.com/backend-api/codex/responses", body)
                mitm_addon.request(_FakeFlow(codex_lite))
                self.assertEqual(json.loads(codex_lite.body), body)

                compact = _FakeRequest("https://chatgpt.com/backend-api/codex/responses/compact", body)
                mitm_addon.request(_FakeFlow(compact))
                self.assertEqual(json.loads(compact.body), body)

    def test_mitm_websocket_passthrough_and_usage_stats(self) -> None:
        class _FakeReq:
            pretty_url = "wss://chatgpt.com/backend-api/codex/responses"
            url = pretty_url

        class _FakeWsMsg:
            def __init__(self, text_val: str, from_client: bool) -> None:
                self.is_text = True
                self.from_client = from_client
                self.content = text_val.encode("utf-8")

            @property
            def text(self) -> str:
                return self.content.decode("utf-8")

        class _FakeWs:
            def __init__(self) -> None:
                self.messages: list[_FakeWsMsg] = []

        class _FakeFlow:
            def __init__(self) -> None:
                self.request = _FakeReq()
                self.websocket = _FakeWs()

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            cfg = Config(ledger_path=ledger)
            orig_cfg = mitm_addon._CFG
            orig_store = mitm_addon._STORE
            try:
                mitm_addon._CFG = cfg
                mitm_addon._STORE = FrozenPrefixStore()

                flow = _FakeFlow()
                req_msg = _FakeWsMsg(
                    json.dumps(
                        {
                            "type": "response.create",
                            "input": [{"type": "message", "role": "user", "content": "hello"}],
                        }
                    ),
                    from_client=True,
                )
                flow.websocket.messages.append(req_msg)
                mitm_addon.websocket_message(flow)

                resp_msg = _FakeWsMsg(
                    json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "model": "gpt-test",
                                "usage": {
                                    "input_tokens": 1200,
                                    "input_tokens_details": {"cached_tokens": 900},
                                    "output_tokens": 150,
                                    "output_tokens_details": {"reasoning_tokens": 45},
                                }
                            },
                        }
                    ),
                    from_client=False,
                )
                flow.websocket.messages.append(resp_msg)
                mitm_addon.websocket_message(flow)
            finally:
                mitm_addon._CFG = orig_cfg
                mitm_addon._STORE = orig_store

            stats = collect_stats(cfg, mitm_port=59999)
            self.assertEqual(stats["events"], 2)
            self.assertEqual(stats["mitm_requests"], 1)
            self.assertEqual(stats["mitm_rewritten"], 0)
            self.assertGreaterEqual(stats["mitm_codex_requests"], 1)
            self.assertEqual(stats["prompt_tokens"], 1200)
            self.assertEqual(stats["cached_tokens"], 900)
            self.assertEqual(stats["uncached_tokens"], 300)
            self.assertEqual(stats["output_tokens"], 150)
            metrics = collect_metrics(cfg, mitm_port=59999)
            self.assertEqual(metrics["mitm"]["output_usage"]["reasoning_tokens"], 45)
            self.assertEqual(metrics["mitm"]["output_usage"]["recent"][0]["model"], "gpt-test")

    def test_mitm_non_responses_traffic_does_not_mark_responses_connected(self) -> None:
        class _FakeGetReq:
            method = "GET"
            pretty_url = "https://chatgpt.com/backend-api/codex/models?client_version=0.171.0"
            url = pretty_url

            def get_text(self, strict: bool = False) -> str:
                return ""

        class _FakeGetFlow:
            def __init__(self) -> None:
                self.request = _FakeGetReq()

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            cfg = Config(ledger_path=ledger)
            orig_cfg = mitm_addon._CFG
            try:
                mitm_addon._CFG = cfg
                mitm_addon.request(_FakeGetFlow())
            finally:
                mitm_addon._CFG = orig_cfg

            self.assertFalse(ledger.exists())
            closed_stats = collect_stats(cfg, mitm_port=59999)
            self.assertEqual(closed_stats["events"], 0)
            self.assertEqual(closed_stats["tokens_saved"], 0)
            self.assertEqual(closed_stats["mitm_requests"], 0)
            self.assertEqual(closed_stats["mitm_codex_requests"], 1)
            self.assertEqual(closed_stats["mitm_last_endpoint"], "GET https://chatgpt.com/backend-api/codex/models")
            self.assertIsNotNone(closed_stats["mitm_last_seen_ts"])
            self.assertFalse(closed_stats["mitm_connected"])

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
                srv.bind(("127.0.0.1", 0))
                srv.listen(1)
                open_port = srv.getsockname()[1]
                open_stats = collect_stats(cfg, mitm_port=open_port)
                self.assertFalse(open_stats["mitm_connected"])

    def test_mitm_delta_request_condenses_large_tool_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            cfg = Config(ledger_path=ledger)
            big_out = "\n".join(f"mcp row {i}: status ok" for i in range(400))
            payload = {
                "type": "response.create",
                "previous_response_id": "resp_prev_1",
                "input": [{"type": "function_call_output", "call_id": "c1", "output": big_out}],
            }
            raw_bytes = len(json.dumps(payload).encode("utf-8"))
            new_payload, stats = mitm_addon._handle_responses_request_payload(
                payload,
                raw_bytes,
                "https://chatgpt.com/backend-api/codex/responses",
                "mitm_ws",
                cfg=cfg,
                store=FrozenPrefixStore(),
            )
            self.assertIsNotNone(new_payload)
            self.assertTrue(stats["rewritten"])
            dash_stats = collect_stats(cfg, mitm_port=59999)
            self.assertEqual(dash_stats["mitm_requests"], 1)
            self.assertEqual(dash_stats["mitm_rewritten"], 1)
            self.assertGreater(dash_stats["tokens_saved"], 0)

    def test_cert_sha1_thumbprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pem_path = Path(tmp) / "test-ca.pem"
            raw_der = b"codex-frostbyte-dummy-cert-der"
            b64 = base64.b64encode(raw_der).decode("ascii")
            pem_path.write_text(
                f"-----BEGIN CERTIFICATE-----\n{b64}\n-----END CERTIFICATE-----\n",
                encoding="utf-8",
            )
            expected = hashlib.sha1(raw_der).hexdigest().lower()
            self.assertEqual(cert_sha1_thumbprint(pem_path), expected)
            self.assertIsNone(cert_sha1_thumbprint(Path(tmp) / "missing.pem"))

    def test_mitm_allow_hosts_regex(self) -> None:
        pat = re.compile(MITM_ALLOW_HOSTS_REGEX)
        for host in (
            "chatgpt.com:443",
            "ab.chatgpt.com:443",
            "api.openai.com:443",
            "codex-cloud-environments.chatgpt.com:443",
        ):
            self.assertIsNotNone(pat.search(host), host)
        for host in (
            "update.code.visualstudio.com:443",
            "marketplace.visualstudio.com:443",
            "github.com:443",
        ):
            self.assertIsNone(pat.search(host), host)

    def test_hook_bypass_matches_powershell_quoted_env(self) -> None:
        from codex_frostbyte.hook import should_skip_command

        self.assertTrue(should_skip_command("$env:FROSTBYTE_BYPASS='1'; codex exec --json \"hi\""))
        self.assertTrue(should_skip_command('$env:FROSTBYTE_BYPASS="1"; pytest'))
        self.assertTrue(should_skip_command("FROSTBYTE_BYPASS=true python app.py"))
        self.assertFalse(should_skip_command("git diff -- src/app.py"))

    def test_mitm_websocket_propagates_session_id_to_ledger_and_usage(self) -> None:
        class _FakeReq:
            pretty_url = "wss://chatgpt.com/backend-api/codex/responses"
            url = pretty_url
            headers = {"session_id": "sess-ws-42"}

        class _FakeWsMsg:
            def __init__(self, text_val: str, from_client: bool) -> None:
                self.is_text = True
                self.from_client = from_client
                self.content = text_val.encode("utf-8")

            @property
            def text(self) -> str:
                return self.content.decode("utf-8")

        class _FakeWs:
            def __init__(self) -> None:
                self.messages: list[_FakeWsMsg] = []

        class _FakeFlow:
            def __init__(self) -> None:
                self.request = _FakeReq()
                self.websocket = _FakeWs()

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            cfg = Config(ledger_path=ledger)
            orig_cfg = mitm_addon._CFG
            orig_store = mitm_addon._STORE
            try:
                mitm_addon._CFG = cfg
                mitm_addon._STORE = FrozenPrefixStore()
                flow = _FakeFlow()
                flow.websocket.messages.append(
                    _FakeWsMsg(
                        json.dumps(
                            {
                                "type": "response.create",
                                "prompt_cache_key": "sess-ws-42",
                                "input": [{"type": "message", "role": "user", "content": "hi"}],
                            }
                        ),
                        from_client=True,
                    )
                )
                mitm_addon.websocket_message(flow)
                flow.websocket.messages.append(
                    _FakeWsMsg(
                        json.dumps(
                            {
                                "type": "response.completed",
                                "response": {
                                    "model": "gpt-test",
                                    "usage": {
                                        "input_tokens": 500,
                                        "input_tokens_details": {"cached_tokens": 400},
                                        "output_tokens": 50,
                                    },
                                },
                            }
                        ),
                        from_client=False,
                    )
                )
                mitm_addon.websocket_message(flow)
                mitm_addon.websocket_end(flow)
            finally:
                mitm_addon._CFG = orig_cfg
                mitm_addon._STORE = orig_store

            rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 2)
            self.assertEqual([r["session_id"] for r in rows], ["sess-ws-42", "sess-ws-42"])
            self.assertNotIn(id(flow), mitm_addon._FLOW_SESSION_IDS)

    def test_condenser_git_diff_uses_diff_filter_and_ndjson_keeps_completion(self) -> None:
        from codex_frostbyte.cache import is_idempotent_command
        from codex_frostbyte.condenser import condense, resolve_command_caps

        d_bytes, d_lines, d_cat = resolve_command_caps("git diff -- src/app.py")
        self.assertEqual((d_bytes, d_lines, d_cat), (4096, 120, "diff"))
        u_bytes, _u_lines, u_cat = resolve_command_caps("py -3.11 -m unittest discover -s tests -v")
        self.assertEqual((u_bytes, u_cat), (2560, "log"))

        self.assertFalse(is_idempotent_command("git status"))
        self.assertFalse(is_idempotent_command("git diff -- src/app.py"))
        self.assertFalse(is_idempotent_command("Get-Content NotesForCodex.md"))
        self.assertTrue(is_idempotent_command("git --version"))

        diff_lines = [
            "diff --git a/src/app.py b/src/app.py",
            "--- a/src/app.py",
            "+++ b/src/app.py",
            "@@ -1,5 +1,200 @@",
        ] + [f"+    item_{i} = {i}," for i in range(180)]
        diff_res = condense("\n".join(diff_lines), max_bytes=2500, max_lines=40, kind=d_cat, command="git diff -- src/app.py")
        self.assertEqual(diff_res.strategy, "diff_filter")
        self.assertNotIn("log lines omitted", diff_res.text)
        self.assertIn("+    item_0 = 0,", diff_res.text)
        self.assertIn("+    item_179 = 179,", diff_res.text)

        ndjson_lines = [
            json.dumps({"type": "thread.started", "thread_id": "t1"}),
            *[json.dumps({"type": "item.started", "item": {"id": f"i{k}", "type": "command_execution"}}) for k in range(12)],
            json.dumps({"type": "item.completed", "item": {"id": "i12", "type": "command_execution", "exit_code": 1, "aggregated_output": "tool failed"}}),
            json.dumps({"type": "item.completed", "item": {"id": "i13", "type": "agent_message", "text": "Final answer OK"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 10}}),
            "2026-12-01T17:00:00Z WARN trailing notice",
        ]
        nd_res = condense("\n".join(ndjson_lines), max_bytes=900, max_lines=20, command="codex exec --json")
        self.assertIn("Final answer OK", nd_res.text)
        self.assertIn("turn.completed", nd_res.text)


if __name__ == "__main__":
    unittest.main()
