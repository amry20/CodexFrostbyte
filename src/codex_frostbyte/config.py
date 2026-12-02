"""Configuration loader for CodexFrostByte."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None:
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


def codex_home() -> Path:
    """Return the active Codex home directory ($CODEX_HOME or ~/.codex)."""
    env = os.environ.get("CODEX_HOME", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".codex"


def _server_compact_threshold(base: Path) -> int:
    """Load persistent compaction setting; an environment variable takes priority."""
    config_path = base / "config.toml"
    threshold = 0
    if config_path.is_file():
        with config_path.open("rb") as config_file:
            data = tomllib.load(config_file)
        compaction = data.get("compaction", {})
        if not isinstance(compaction, dict):
            raise ValueError(f"[compaction] must be a TOML table in {config_path}")
        threshold = compaction.get("server_compact_threshold", 0)
        if isinstance(threshold, bool) or not isinstance(threshold, int):
            raise ValueError(f"server_compact_threshold must be an integer in {config_path}")
    threshold = _env_int("FROSTBYTE_SERVER_COMPACT_THRESHOLD", threshold)
    if threshold != 0 and threshold < 20_000:
        raise ValueError("server_compact_threshold must be 0 or at least 20000")
    return threshold


def _stable_prompt_cache_key(base: Path) -> bool:
    """Load the opt-in cache routing experiment without changing prompt content."""
    config_path = base / "config.toml"
    enabled = False
    if config_path.is_file():
        with config_path.open("rb") as config_file:
            data = tomllib.load(config_file)
        cache = data.get("cache", {})
        if not isinstance(cache, dict):
            raise ValueError(f"[cache] must be a TOML table in {config_path}")
        enabled = cache.get("stable_prompt_cache_key", False)
        if not isinstance(enabled, bool):
            raise ValueError(f"stable_prompt_cache_key must be a boolean in {config_path}")
    return _env_bool("FROSTBYTE_STABLE_PROMPT_CACHE_KEY", enabled)


def _rewrite_cached_history(base: Path) -> bool:
    """Rewrite old turns by default to reduce total input tokens."""
    config_path = base / "config.toml"
    enabled = True
    if config_path.is_file():
        with config_path.open("rb") as config_file:
            data = tomllib.load(config_file)
        compaction = data.get("compaction", {})
        if not isinstance(compaction, dict):
            raise ValueError(f"[compaction] must be a TOML table in {config_path}")
        enabled = compaction.get("rewrite_cached_history", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"rewrite_cached_history must be a boolean in {config_path}")
    return _env_bool("FROSTBYTE_REWRITE_CACHED_HISTORY", enabled)


def _compaction_bool(base: Path, key: str, env_name: str, default: bool) -> bool:
    config_path = base / "config.toml"
    val = default
    if config_path.is_file():
        with config_path.open("rb") as config_file:
            data = tomllib.load(config_file)
        compaction = data.get("compaction", {})
        if isinstance(compaction, dict) and key in compaction:
            raw = compaction[key]
            if not isinstance(raw, bool):
                raise ValueError(f"{key} must be a boolean in {config_path}")
            val = raw
    return _env_bool(env_name, val)


def _compaction_int(base: Path, key: str, env_name: str, default: int, *, minimum: int = 1) -> int:
    config_path = base / "config.toml"
    val = default
    if config_path.is_file():
        with config_path.open("rb") as config_file:
            data = tomllib.load(config_file)
        compaction = data.get("compaction", {})
        if isinstance(compaction, dict) and key in compaction:
            raw = compaction[key]
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ValueError(f"{key} must be an integer in {config_path}")
            val = raw
    resolved = _env_int(env_name, val)
    return max(minimum, resolved)


@dataclass(frozen=True)
class Config:
    """Runtime configuration resolved from a config file and environment variables."""

    bypass: bool = False
    max_lines: int = 60
    max_bytes: int = 4_096
    search_max_bytes: int = 2_048
    log_max_bytes: int = 2_560
    file_max_bytes: int = 2_560
    cache_ttl: int = 300
    cache_enabled: bool = True
    ledger_path: Path = Path.home() / ".codex" / "frostbyte" / "ledger.jsonl"
    cache_dir: Path = Path.home() / ".codex" / "frostbyte" / "cache"
    mitm_port: int = 8083
    dashboard_port: int = 8788
    server_compact_threshold: int = 0
    stable_prompt_cache_key: bool = False
    rewrite_cached_history: bool = True
    auto_compact_enabled: bool = True
    auto_compact_min_items: int = 40
    auto_compact_min_chars: int = 140_000
    auto_compact_tail_keep: int = 8
    delta_output_threshold: int = 3_000
    delta_output_budget: int = 2_000
    delta_file_threshold: int = 8_000
    delta_file_budget: int = 6_000
    auto_rollover_enabled: bool = True
    auto_rollover_token_limit: int = 75_000
    auto_rollover_tail_keep: int = 4

    @classmethod
    def from_env(cls) -> Config:
        base = codex_home() / "frostbyte"
        ledger = Path(os.environ.get("FROSTBYTE_LEDGER_PATH", str(base / "ledger.jsonl"))).expanduser()
        cache = Path(os.environ.get("FROSTBYTE_CACHE_DIR", str(base / "cache"))).expanduser()
        return cls(
            bypass=_env_bool("FROSTBYTE_BYPASS", False),
            max_lines=_env_int("FROSTBYTE_MAX_LINES", 60),
            max_bytes=_env_int("FROSTBYTE_MAX_BYTES", 4_096),
            search_max_bytes=_env_int("FROSTBYTE_SEARCH_MAX_BYTES", 2_048),
            log_max_bytes=_env_int("FROSTBYTE_LOG_MAX_BYTES", 2_560),
            file_max_bytes=_env_int("FROSTBYTE_FILE_MAX_BYTES", 2_560),
            cache_ttl=_env_int("FROSTBYTE_CACHE_TTL", 300),
            cache_enabled=_env_bool("FROSTBYTE_CACHE", True),
            ledger_path=ledger,
            cache_dir=cache,
            mitm_port=_env_int("FROSTBYTE_CODEX_MITM_PORT", 8083),
            dashboard_port=_env_int("FROSTBYTE_CODEX_DASHBOARD_PORT", 8788),
            server_compact_threshold=_server_compact_threshold(base),
            stable_prompt_cache_key=_stable_prompt_cache_key(base),
            rewrite_cached_history=_rewrite_cached_history(base),
            auto_compact_enabled=_compaction_bool(base, "auto_compact_enabled", "FROSTBYTE_AUTO_COMPACT", True),
            auto_compact_min_items=_compaction_int(
                base, "auto_compact_min_items", "FROSTBYTE_AUTO_COMPACT_MIN_ITEMS", 40, minimum=10
            ),
            auto_compact_min_chars=_compaction_int(
                base, "auto_compact_min_chars", "FROSTBYTE_AUTO_COMPACT_MIN_CHARS", 140_000, minimum=10_000
            ),
            auto_compact_tail_keep=_compaction_int(
                base, "auto_compact_tail_keep", "FROSTBYTE_AUTO_COMPACT_TAIL_KEEP", 8, minimum=2
            ),
            delta_output_threshold=_env_int("FROSTBYTE_DELTA_OUTPUT_THRESHOLD", 3_000),
            delta_output_budget=_env_int("FROSTBYTE_DELTA_OUTPUT_BUDGET", 2_000),
            delta_file_threshold=_env_int("FROSTBYTE_DELTA_FILE_THRESHOLD", 8_000),
            delta_file_budget=_env_int("FROSTBYTE_DELTA_FILE_BUDGET", 6_000),
            auto_rollover_enabled=_compaction_bool(base, "auto_rollover_enabled", "FROSTBYTE_AUTO_ROLLOVER", True),
            auto_rollover_token_limit=_compaction_int(
                base, "auto_rollover_token_limit", "FROSTBYTE_AUTO_ROLLOVER_TOKEN_LIMIT", 75_000, minimum=10_000
            ),
            auto_rollover_tail_keep=_compaction_int(
                base, "auto_rollover_tail_keep", "FROSTBYTE_AUTO_ROLLOVER_TAIL_KEEP", 4, minimum=1
            ),
        )
