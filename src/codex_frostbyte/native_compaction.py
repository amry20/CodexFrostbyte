"""Configure Codex's own automatic context compaction safely."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import tempfile
import tomllib


_KEY = "model_auto_compact_token_limit"
_ROOT_KEY_RE = re.compile(r"^model_auto_compact_token_limit\s*=.*$", re.MULTILINE)
_TABLE_RE = re.compile(r"^\s*\[", re.MULTILINE)


def set_native_auto_compact_limit(config_path: Path, limit: int) -> tuple[bool, Path | None]:
    """Set Codex's native token limit, preserving all unrelated config and a backup."""
    if limit < 20_000:
        raise ValueError("native auto-compact limit must be at least 20000 tokens")
    raw = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    parsed = tomllib.loads(raw)
    existing = parsed.get(_KEY)
    if existing == limit:
        return False, None
    if existing is not None and (isinstance(existing, bool) or not isinstance(existing, int)):
        raise ValueError(f"{_KEY} must be an integer in {config_path}")

    root_end = _TABLE_RE.search(raw)
    prefix_end = root_end.start() if root_end else len(raw)
    prefix, rest = raw[:prefix_end], raw[prefix_end:]
    setting = f"{_KEY} = {limit}"
    if _ROOT_KEY_RE.search(prefix):
        prefix = _ROOT_KEY_RE.sub(setting, prefix, count=1)
    else:
        prefix = setting + "\n" + prefix
    updated = prefix + rest
    tomllib.loads(updated)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if config_path.exists():
        suffix = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = config_path.with_name(f"{config_path.name}.frostbyte-{suffix}.bak")
        shutil.copy2(config_path, backup)

    fd, tmp_name = tempfile.mkstemp(prefix=".frostbyte-", suffix=".tmp", dir=config_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as temp_file:
            temp_file.write(updated)
        os.replace(tmp_name, config_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return True, backup
