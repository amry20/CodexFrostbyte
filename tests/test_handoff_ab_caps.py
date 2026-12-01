from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codex_frostbyte.cli import main as cli_main
from codex_frostbyte.condenser import condense, resolve_command_caps
from codex_frostbyte.config import Config
from codex_frostbyte.dashboard import collect_metrics, make_handler
from codex_frostbyte.experiments import (
    clear_experiments,
    record_experiment,
    summarize_experiments,
)
from codex_frostbyte.handoff import (
    build_handoff_summary,
    find_latest_session,
    read_session_telemetry,
)
from codex_frostbyte.installer import install_codex
from codex_frostbyte.ledger import record_saving
from codex_frostbyte.runner import exec_condensed


def _write_sample_session(
    path: Path,
    *,
    session_id: str,
    cwd: str = "d:/REPO/demo",
    input_tokens: int = 40000,
    cached_tokens: int = 30000,
    output_tokens: int = 1200,
    primary_quota: float = 18.5,
    secondary_quota: float = 42.0,
    compactions: int = 1,
    bold_decision: str = "**Verified** auth middleware in `src/auth.py`.",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "timestamp": "2026-12-01T10:00:00Z",
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": cwd, "timestamp": "2026-12-01T10:00:00Z"},
        },
        {
            "timestamp": "2026-12-01T10:00:01Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "# AGENTS.md instructions\nignore me"}],
            },
        },
        {
            "timestamp": "2026-12-01T10:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Fix token refresh bug in src/auth.py"}],
            },
        },
        {
            "timestamp": "2026-12-01T10:00:03Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "input": "*** Begin Patch\n*** Update File: src/auth.py\n@@\n*** End Patch",
            },
        },
        *([{"timestamp": "2026-12-01T10:00:04Z", "type": "compacted", "payload": {}}] * compactions),
        {
            "timestamp": "2026-12-01T10:00:05Z",
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": input_tokens,
                        "cached_input_tokens": cached_tokens,
                        "output_tokens": output_tokens,
                        "reasoning_output_tokens": 300,
                        "total_tokens": input_tokens + output_tokens,
                    }
                },
                "rate_limits": {
                    "primary": {"used_percent": primary_quota, "window_minutes": 300},
                    "secondary": {"used_percent": secondary_quota, "window_minutes": 10080},
                },
            },
        },
        {
            "timestamp": "2026-12-01T10:00:06Z",
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "last_agent_message": (
                    f"- {bold_decision}\n"
                    "- Updated `tests/test_auth.py`.\n"
                    "- Next: run integration tests on staging."
                ),
            },
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


class TestHandoff(unittest.TestCase):
    def test_find_read_and_build_handoff_preserves_bold_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "sessions"
            older = root / "2026" / "12" / "01" / "rollout-old.jsonl"
            newer = root / "2026" / "12" / "01" / "rollout-new-abc123.jsonl"
            _write_sample_session(older, session_id="old-0001", input_tokens=1000)
            time.sleep(0.02)
            _write_sample_session(newer, session_id="new-abc123", input_tokens=45000, cached_tokens=36000)

            self.assertEqual(find_latest_session(sessions_root=root), newer)
            self.assertEqual(find_latest_session(sessions_root=root, session_id="old-0001"), older)

            tel = read_session_telemetry(newer)
            self.assertEqual(tel["session_id"], "new-abc123")
            self.assertEqual(tel["compactions"], 1)
            self.assertEqual(tel["user_messages"], ["Fix token refresh bug in src/auth.py"])
            self.assertIn("src/auth.py", tel["files"])
            self.assertIn("tests/test_auth.py", tel["files"])
            self.assertEqual(tel["rate_limits"]["primary"]["used_percent"], 18.5)

            summary = build_handoff_summary(newer, max_chars=900)
            self.assertLessEqual(len(summary), 900)
            self.assertIn("**Verified** auth middleware", summary)
            self.assertIn("## Important Files", summary)
            self.assertIn("## Remaining Work", summary)
            self.assertIn("## Context Telemetry:", summary)
            self.assertIn("5h_quota_used=18.5%", summary)


class TestExperiments(unittest.TestCase):
    def test_record_summarize_and_clear_ab_experiments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ledger = base / "ledger.jsonl"
            sessions = base / "sessions"
            s_base = sessions / "rollout-base.jsonl"
            s_treat = sessions / "rollout-treat.jsonl"
            _write_sample_session(
                s_base,
                session_id="sess-base",
                input_tokens=50000,
                cached_tokens=25000,
                output_tokens=2000,
                primary_quota=20.0,
                compactions=2,
            )
            _write_sample_session(
                s_treat,
                session_id="sess-treat",
                input_tokens=30000,
                cached_tokens=24000,
                output_tokens=1200,
                primary_quota=12.0,
                compactions=0,
            )
            record_saving(
                ledger,
                source="hook",
                command="pytest",
                original_bytes=10000,
                condensed_bytes=1000,
                session_id="sess-treat",
            )

            b_entry = record_experiment(
                ledger,
                label="baseline",
                task_id="t1",
                session_path=s_base,
                quota_delta_percent=8.0,
            )
            t_entry = record_experiment(
                ledger,
                label="treatment",
                task_id="t1",
                session_path=s_treat,
                quota_delta_percent=4.0,
            )
            self.assertEqual(b_entry["uncached_input_tokens"], 25000)
            self.assertEqual(t_entry["uncached_input_tokens"], 6000)
            self.assertEqual(t_entry["saved_bytes"], 9000)

            summary = summarize_experiments(ledger)
            self.assertEqual(summary["total_runs"], 2)
            self.assertEqual(summary["comparison"]["uncached_input_tokens_delta_percent"], -76.0)
            self.assertEqual(summary["comparison"]["output_tokens_delta_percent"], -40.0)
            self.assertEqual(summary["comparison"]["quota_delta_percent_change"], -50.0)

            clear_experiments(ledger)
            self.assertEqual(summarize_experiments(ledger)["total_runs"], 0)


class TestCommandCaps(unittest.TestCase):
    def test_resolve_command_caps_and_max_lines_enforcement(self) -> None:
        s_bytes, s_lines, s_cat = resolve_command_caps("rg -n foo src/")
        self.assertEqual((s_bytes, s_lines, s_cat), (2048, 45, "search"))
        l_bytes, l_lines, l_cat = resolve_command_caps("pytest -q")
        self.assertEqual((l_bytes, l_lines, l_cat), (2560, 60, "log"))
        f_bytes, f_lines, f_cat = resolve_command_caps("Get-Content app.py")
        self.assertEqual((f_bytes, f_lines, f_cat), (2560, 50, "file"))
        d_bytes, d_lines, d_cat = resolve_command_caps("python build.py")
        self.assertEqual((d_bytes, d_lines, d_cat), (4096, 60, "default"))

        # Short lines (< max_bytes total) but exceeding max_lines must still condense
        many_short_lines = "\n".join(f"item_{i:03d}" for i in range(120))
        self.assertLess(len(many_short_lines.encode("utf-8")), 4096)
        res = condense(many_short_lines, max_bytes=4096, max_lines=30)
        self.assertTrue(res.condensed)
        self.assertLessEqual(res.out_lines, 30)

    def test_runner_applies_stricter_search_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = Config(
                cache_enabled=False,
                cache_dir=base / "cache",
                ledger_path=base / "ledger.jsonl",
                max_bytes=4096,
                max_lines=60,
                search_max_bytes=1024,
            )
            fake_out = "\n".join(f"src/file_{i:03d}.py: match line content padding text" for i in range(120))
            buf = io.StringIO()
            with patch("codex_frostbyte.runner._run_shell", return_value=(0, fake_out, "")), redirect_stdout(buf):
                rc = exec_condensed("rg -n match src/", config=cfg)
            self.assertEqual(rc, 0)
            rendered = buf.getvalue()
            self.assertIn("[frostbyte: condensed", rendered)
            self.assertLessEqual(len(rendered.encode("utf-8")), 1150)


class TestInstallerCliDashboard(unittest.TestCase):
    def test_install_sets_default_native_compact_and_preserves_existing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            install_codex(home)
            cfg_text = (home / "config.toml").read_text(encoding="utf-8")
            agents_text = (home / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("model_auto_compact_token_limit = 80000", cfg_text)
            self.assertIn("codex-frostbyte handoff", agents_text)

            # Existing custom limit should be preserved on re-install
            (home / "config.toml").write_text(
                'model_auto_compact_token_limit = 64000\n\n[features]\nhooks = true\n',
                encoding="utf-8",
            )
            install_codex(home)
            self.assertIn("model_auto_compact_token_limit = 64000", (home / "config.toml").read_text(encoding="utf-8"))

    def test_cli_handoff_ab_and_dashboard_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            codex_dir = base / "codex_home"
            sessions_dir = codex_dir / "sessions" / "2026" / "12" / "01"
            sess_file = sessions_dir / "rollout-cli-test.jsonl"
            _write_sample_session(sess_file, session_id="cli-sess-1")
            ledger = base / "ledger.jsonl"

            env = {
                "CODEX_HOME": str(codex_dir),
                "FROSTBYTE_LEDGER_PATH": str(ledger),
                "FROSTBYTE_CACHE_DIR": str(base / "cache"),
            }
            with patch.dict(os.environ, env, clear=False):
                out_h = io.StringIO()
                with redirect_stdout(out_h):
                    self.assertEqual(cli_main(["handoff", "--max-chars", "1200"]), 0)
                self.assertIn("cli-sess-1", out_h.getvalue())

                out_rec = io.StringIO()
                with redirect_stdout(out_rec):
                    self.assertEqual(
                        cli_main(["ab", "record", "--label", "baseline", "--task", "t1", "--quota-delta", "5.5"]),
                        0,
                    )
                self.assertIn("Recorded baseline", out_rec.getvalue())

                out_rep = io.StringIO()
                with redirect_stdout(out_rep):
                    self.assertEqual(cli_main(["ab", "report", "--json"]), 0)
                rep_data = json.loads(out_rep.getvalue())
                self.assertEqual(rep_data["total_runs"], 1)

                cfg = Config.from_env()
                metrics = collect_metrics(cfg, mitm_port=18083)
                self.assertEqual(metrics["session"]["session_id"], "cli-sess-1")
                self.assertEqual(metrics["experiments"]["total_runs"], 1)

                server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_port=18083))
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with urlopen(f"http://127.0.0.1:{port}/api/handoff", timeout=3) as resp:
                        h_payload = json.loads(resp.read().decode("utf-8"))
                    self.assertIn("cli-sess-1", h_payload["summary"])
                    with urlopen(f"http://127.0.0.1:{port}/api/experiments", timeout=3) as resp:
                        e_payload = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(e_payload["total_runs"], 1)
                finally:
                    server.shutdown()
                    server.server_close()

                out_clr = io.StringIO()
                with redirect_stdout(out_clr):
                    self.assertEqual(cli_main(["ab", "clear"]), 0)
                self.assertEqual(summarize_experiments(ledger)["total_runs"], 0)

    def test_handoff_dedups_compaction_pairs_and_normalizes_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sess = Path(tmp) / "rollout.jsonl"
            records = [
                {"type": "session_meta", "payload": {"id": "cmp-1", "cwd": r"D:\Repo"}},
                {
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call",
                        "name": "exec_command",
                        "input": '{"cmd": "Get-Content C:\\\\Users\\\\User\\\\AGENTS.md"}',
                    },
                },
                {"type": "compacted", "payload": {"replacement_history": []}},
                {"type": "event_msg", "payload": {"type": "context_compacted"}},
                {"type": "compacted", "payload": {"replacement_history": []}},
                {"type": "event_msg", "payload": {"type": "context_compacted"}},
            ]
            sess.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
            tel = read_session_telemetry(sess)
            self.assertEqual(tel["compactions"], 2)
            self.assertIn(r"C:\Users\User\AGENTS.md", tel["files"])
            self.assertNotIn(r"C:\\Users\\User\\AGENTS.md", tel["files"])

    def test_ab_record_rejects_missing_session_without_polluting_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ledger = home / "frostbyte" / "ledger.jsonl"
            env = {
                "CODEX_HOME": str(home),
                "FROSTBYTE_LEDGER": str(ledger),
            }
            with patch.dict(os.environ, env, clear=False):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli_main(["ab", "record", "--label", "baseline", "--task", "t1", "--session-id", "does-not-exist"])
                self.assertEqual(rc, 1)
                self.assertIn("not found", err.getvalue().lower())
                self.assertEqual(summarize_experiments(ledger)["total_runs"], 0)


if __name__ == "__main__":
    unittest.main()
