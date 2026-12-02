"""Tests for configuring Codex's native auto-compaction."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codex_frostbyte.cli import _cmd_doctor
from codex_frostbyte.config import Config
from codex_frostbyte.installer import install_codex
from codex_frostbyte.native_compaction import set_native_auto_compact_limit


class TestNativeCompaction(unittest.TestCase):
    def test_preserves_tables_and_writes_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            original = 'model = "gpt-6-sol"\n\n[features]\nhooks = true\n'
            config.write_text(original, encoding="utf-8")
            changed, backup = set_native_auto_compact_limit(config, 80_000)
            self.assertTrue(changed)
            self.assertIsNotNone(backup)
            assert backup is not None
            self.assertEqual(backup.read_text(encoding="utf-8"), original)
            parsed = tomllib.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(parsed["model_auto_compact_token_limit"], 80_000)
            self.assertEqual(parsed["features"]["hooks"], True)
            changed, backup = set_native_auto_compact_limit(config, 80_000)
            self.assertFalse(changed)
            self.assertIsNone(backup)

    def test_updates_existing_root_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(
                'model_auto_compact_token_limit = 90000\n[features]\nhooks = true\n',
                encoding="utf-8",
            )
            set_native_auto_compact_limit(config, 80_000)
            parsed = tomllib.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(parsed["model_auto_compact_token_limit"], 80_000)

    def test_rejects_invalid_limit_without_modifying_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text('model = "gpt-6-sol"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                set_native_auto_compact_limit(config, 100)
            self.assertEqual(config.read_text(encoding="utf-8"), 'model = "gpt-6-sol"\n')

    def test_doctor_warns_when_native_compact_limit_too_low(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_dir = Path(tmp)
            install_codex(target_dir=codex_dir, native_compact_limit=30_000)
            buf = StringIO()
            with redirect_stdout(buf):
                _cmd_doctor(codex_dir)
            self.assertIn("[WARN] Native auto-compact limit: 30000 tokens is too low", buf.getvalue())

    def test_config_reads_delta_output_env_overrides(self) -> None:
        with patch.dict(
            os.environ,
            {
                "FROSTBYTE_DELTA_OUTPUT_THRESHOLD": "1500",
                "FROSTBYTE_DELTA_OUTPUT_BUDGET": "900",
            },
        ):
            cfg = Config.from_env()
        self.assertEqual(cfg.delta_output_threshold, 1500)
        self.assertEqual(cfg.delta_output_budget, 900)


if __name__ == "__main__":
    unittest.main()
