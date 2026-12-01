"""Tests for configuring Codex's native auto-compaction."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import tomllib
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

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


if __name__ == "__main__":
    unittest.main()
