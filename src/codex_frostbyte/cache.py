"""Idempotent command TTL cache for AntigravityFrostByte."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

_IDEMPOTENT_RE = re.compile(
    r"^\s*(?:"
    r"git\s+(?:status|diff|log|branch|show|rev-parse|remote\s+-v|tag)"
    r"|ls(?:\s|$)"
    r"|dir(?:\s|$)"
    r"|pwd(?:\s|$)"
    r"|which\s+"
    r"|where(?:\.exe)?\s+"
    r"|rg(?:\s|$)"
    r"|grep(?:\s|$)"
    r"|findstr(?:\s|$)"
    r"|Select-String(?:\s|$)"
    r"|cat(?:\s|$)"
    r"|head(?:\s|$)"
    r"|tail(?:\s|$)"
    r"|Get-ChildItem(?:\s|$)"
    r"|Get-Location(?:\s|$)"
    r"|Get-Content(?:\s|$)"
    r"|(?:python|python3|node|uv|rtk|frostbyte|git|rustc|cargo|go)\s+--version"
    r")",
    re.IGNORECASE,
)

# Reject caching if command contains unquoted shell chaining, redirects, or command substitution
_UNSAFE_SHELL_OP_RE = re.compile(r"[;&|`$<>]")
_DOUBLE_QUOTE_UNSAFE_RE = re.compile(r"(?<!\\)[$`]")


def _strip_safe_quoted(cmd: str) -> str | None:
    """Replace safe quoted arguments with spaces; return None on unclosed quotes."""
    out: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "'":
            end = cmd.find("'", i + 1)
            if end == -1:
                return None
            out.append(" ")
            i = end + 1
        elif ch == '"':
            j = i + 1
            while j < n:
                if cmd[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if cmd[j] == '"':
                    break
                j += 1
            if j >= n:
                return None
            inner = cmd[i + 1 : j]
            if _DOUBLE_QUOTE_UNSAFE_RE.search(inner):
                out.append(cmd[i : j + 1])
            else:
                out.append(" ")
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def is_idempotent_command(cmd: str) -> bool:
    """Return True only for known read-only single commands safe to short-cache."""
    stripped = cmd.strip()
    if not stripped or "\n" in stripped:
        return False
    unquoted = _strip_safe_quoted(stripped)
    if unquoted is None or _UNSAFE_SHELL_OP_RE.search(unquoted):
        return False
    return bool(_IDEMPOTENT_RE.match(stripped))


def cache_key(cmd: str, cwd: str) -> str:
    """Compute stable SHA-256 key from command and working directory."""
    payload = f"{cmd}\0{cwd}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class CacheEntry:
    """Cached command execution result."""

    output: str
    exit_code: int
    raw_bytes: int
    out_bytes: int
    strategy: str
    ts: float


class CommandCache:
    """Filesystem JSON TTL cache keyed by hash(cmd + cwd)."""

    def __init__(self, cache_dir: Path, ttl_seconds: int = 300) -> None:
        self.cache_dir = cache_dir
        self.ttl_seconds = ttl_seconds

    def _entry_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def get(self, cmd: str, cwd: str, now: float | None = None) -> CacheEntry | None:
        if self.ttl_seconds <= 0 or not is_idempotent_command(cmd):
            return None
        path = self._entry_path(cache_key(cmd, cwd))
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

        ts = float(data.get("ts", 0.0))
        current = time.time() if now is None else now
        if current - ts > self.ttl_seconds:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None

        return CacheEntry(
            output=str(data.get("output", "")),
            exit_code=int(data.get("exit_code", 0)),
            raw_bytes=int(data.get("raw_bytes", 0)),
            out_bytes=int(data.get("out_bytes", 0)),
            strategy=str(data.get("strategy", "cache")),
            ts=ts,
        )

    def put(
        self,
        cmd: str,
        cwd: str,
        *,
        output: str,
        exit_code: int,
        raw_bytes: int,
        out_bytes: int,
        strategy: str,
        now: float | None = None,
    ) -> bool:
        if self.ttl_seconds <= 0 or exit_code != 0 or not is_idempotent_command(cmd):
            return False
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._entry_path(cache_key(cmd, cwd))
        payload = {
            "cmd": cmd,
            "cwd": cwd,
            "output": output,
            "exit_code": exit_code,
            "raw_bytes": raw_bytes,
            "out_bytes": out_bytes,
            "strategy": strategy,
            "ts": time.time() if now is None else now,
        }
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(path)
        return True

    def flush(self) -> int:
        """Remove all cached entries and return count deleted."""
        if not self.cache_dir.exists():
            return 0
        removed = 0
        for item in self.cache_dir.glob("*.json"):
            try:
                item.unlink()
                removed += 1
            except OSError:
                pass
        return removed
