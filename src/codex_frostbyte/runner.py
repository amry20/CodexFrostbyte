"""Command execution wrapper that condenses stdout/stderr and tracks savings."""

from __future__ import annotations

import base64
import os
import subprocess
import sys
from pathlib import Path

from .cache import CommandCache, is_idempotent_command
from .condenser import condense, resolve_command_caps
from .config import Config
from .ledger import record_saving


def encode_command_b64(command: str) -> str:
    """Encode a shell command as URL-safe base64 without padding issues."""
    return base64.b64encode(command.encode("utf-8")).decode("ascii")


def decode_command_b64(encoded: str) -> str:
    """Decode a base64-encoded shell command."""
    return base64.b64decode(encoded.encode("ascii")).decode("utf-8")


def _run_shell(command: str) -> tuple[int, str, str]:
    if os.name == "nt":
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    else:
        proc = subprocess.run(
            ["bash", "-lc", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def exec_condensed(
    command: str,
    *,
    config: Config | None = None,
    session_id: str = "",
    bypass: bool = False,
) -> int:
    """Execute `command`, condense combined output, and print result."""
    cfg = config or Config.from_env()
    if bypass or cfg.bypass:
        rc, out, err = _run_shell(command)
        if out:
            sys.stdout.write(out)
        if err:
            sys.stderr.write(err)
        return rc

    cwd = os.getcwd()
    cmd_cache = CommandCache(cfg.cache_dir, ttl_seconds=cfg.cache_ttl)
    if cfg.cache_enabled and is_idempotent_command(command):
        cached = cmd_cache.get(command, cwd)
        if cached is not None:
            sys.stdout.write(cached.output)
            record_saving(
                cfg.ledger_path,
                source="cache",
                command=command,
                original_bytes=cached.raw_bytes,
                condensed_bytes=cached.out_bytes,
                session_id=session_id,
                cache_hit=True,
                exit_code=cached.exit_code,
                strategy="cache",
            )
            return cached.exit_code

    rc, out, err = _run_shell(command)
    combined = out
    if err:
        combined = f"{out}\n{err}".strip("\n") if out else err

    budget_bytes, budget_lines, _cmd_kind = resolve_command_caps(
        command,
        max_bytes=cfg.max_bytes,
        max_lines=cfg.max_lines,
        search_max_bytes=cfg.search_max_bytes,
        log_max_bytes=cfg.log_max_bytes,
        file_max_bytes=cfg.file_max_bytes,
    )
    res = condense(
        combined,
        max_bytes=budget_bytes,
        max_lines=budget_lines,
        kind=_cmd_kind if _cmd_kind != "default" else "",
        command=command,
    )
    orig_bytes = res.raw_bytes

    if res.condensed and orig_bytes > res.out_bytes and orig_bytes > 0:
        final_out = res.text
        cond_bytes = len(final_out.encode("utf-8"))
        if final_out and not final_out.endswith("\n"):
            final_out += "\n"
    else:
        final_out = combined
        cond_bytes = orig_bytes
        if final_out and not final_out.endswith("\n"):
            final_out += "\n"

    if cfg.cache_enabled and rc == 0 and is_idempotent_command(command):
        cmd_cache.put(
            command,
            cwd,
            output=final_out,
            exit_code=rc,
            raw_bytes=orig_bytes,
            out_bytes=cond_bytes,
            strategy=res.strategy,
        )

    record_saving(
        cfg.ledger_path,
        source="exec",
        command=command,
        original_bytes=orig_bytes,
        condensed_bytes=cond_bytes,
        session_id=session_id,
        cache_hit=False,
        exit_code=rc,
        strategy=res.strategy,
    )
    sys.stdout.write(final_out)
    return rc
