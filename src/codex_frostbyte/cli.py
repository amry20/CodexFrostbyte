"""CLI entry point for CodexFrostByte."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from .config import Config, codex_home
from .dashboard import _is_port_open
from .experiments import clear_experiments, record_experiment, summarize_experiments
from .handoff import build_handoff_summary, find_latest_session, read_session_telemetry
from .hook import handle_hook_stdin
from .installer import hook_review_recorded, install_codex, uninstall_codex
from .ledger import read_mitm_activity, summarize_ledger
from .native_compaction import set_native_auto_compact_limit
from .runner import decode_command_b64, exec_condensed
from .supervisor import (
    default_mitm_confdir,
    install_ca_cert_windows,
    is_ca_cert_trusted_windows,
    is_process_running,
    run_supervisor,
)


def _force_utf8_stdio() -> None:
    """Keep Unicode command output printable in Windows consoles using cp1252."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _cmd_hook() -> int:
    raw = sys.stdin.read()
    out = handle_hook_stdin(raw)
    if out:
        sys.stdout.write(out + "\n")
    return 0


def _cmd_exec(args: argparse.Namespace) -> int:
    if args.b64:
        cmd = decode_command_b64(args.b64)
    elif args.command:
        cmd = " ".join(args.command)
    else:
        print("codex-frostbyte exec: missing --b64 or command", file=sys.stderr)
        return 2
    return exec_condensed(cmd, session_id=args.sid or "", bypass=False)


def _cmd_bypass(args: argparse.Namespace) -> int:
    cmd_parts = list(args.command or [])
    if cmd_parts and cmd_parts[0] == "--":
        cmd_parts = cmd_parts[1:]
    if not cmd_parts:
        print("codex-frostbyte bypass: missing command", file=sys.stderr)
        return 2
    return exec_condensed(" ".join(cmd_parts), bypass=True)


def _cmd_install(native_compact_limit: int = 80_000) -> int:
    limit = native_compact_limit if native_compact_limit and native_compact_limit >= 20_000 else None
    paths = install_codex(native_compact_limit=limit)
    print("Installed CodexFrostByte:")
    for k, p in paths.items():
        print(f"  {k}: {p}")
    print("\nNote: In Codex CLI/App, approve the new hook once via `/hooks` if prompted.")
    return 0


def _cmd_uninstall() -> int:
    uninstall_codex()
    print("Uninstalled CodexFrostByte hooks and AGENTS.md block.")
    return 0


def _latest_session_brief(sessions_root: Path | None = None) -> dict[str, object] | None:
    path = find_latest_session(sessions_root=sessions_root)
    if path is None:
        return None
    tel = read_session_telemetry(path)
    usage = tel.get("total_token_usage") or {}
    rl = tel.get("rate_limits") or {}
    primary = rl.get("primary") if isinstance(rl, dict) else {}
    secondary = rl.get("secondary") if isinstance(rl, dict) else {}
    return {
        "session_id": tel.get("session_id") or path.stem,
        "compactions": int(tel.get("compactions") or 0),
        "input_tokens": int(usage.get("input_tokens") or 0),
        "cached_input_tokens": int(usage.get("cached_input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "primary_used_percent": primary.get("used_percent") if isinstance(primary, dict) else None,
        "secondary_used_percent": secondary.get("used_percent") if isinstance(secondary, dict) else None,
    }


def _cmd_stats() -> int:
    cfg = Config.from_env()
    s = summarize_ledger(cfg.ledger_path)
    print(f"Events:          {s['events']}")
    print(f"Original bytes:  {s['original_bytes']:,}")
    print(f"Condensed bytes: {s['condensed_bytes']:,}")
    print(f"Saved bytes:     {s['saved_bytes']:,}")
    print(f"Byte/4 estimate: {s['est_tokens_saved']:,} (not quota saved)")
    brief = _latest_session_brief()
    if brief is not None:
        q5 = brief["primary_used_percent"]
        q7 = brief["secondary_used_percent"]
        q_str = f"5h={q5}%" if q5 is not None else "5h=n/a"
        if q7 is not None:
            q_str += f", 7d={q7}%"
        print(
            f"Latest session:  {brief['session_id']} "
            f"(in={brief['input_tokens']:,}, cached={brief['cached_input_tokens']:,}, "
            f"out={brief['output_tokens']:,}, compactions={brief['compactions']}, {q_str})"
        )
    exp = summarize_experiments(cfg.ledger_path)
    if exp["total_runs"] > 0:
        print(f"A/B experiments: {exp['total_runs']} runs ({', '.join(exp['groups'].keys())})")
    return 0


def _check_codex_hooks(target: Path) -> tuple[bool, bool, Path, Path]:
    """Return `(hook_ok, cfg_ok, hooks_path, cfg_path)` for a Codex config dir."""
    hooks_path = target / "hooks.json"
    hook_ok = False
    if hooks_path.is_file():
        try:
            data = json.loads(hooks_path.read_text(encoding="utf-8", errors="replace"))
            hooks_obj = data.get("hooks")
            pre = hooks_obj.get("PreToolUse", []) if isinstance(hooks_obj, dict) else []
            if not isinstance(pre, list):
                pre = []
            hook_ok = any(
                "codex_frostbyte" in str(h.get("command", "")) or "codex-frostbyte" in str(h.get("command", ""))
                for item in pre
                if isinstance(item, dict)
                for h in item.get("hooks", [])
                if isinstance(h, dict)
            )
        except Exception:
            hook_ok = False

    cfg_path = target / "config.toml"
    cfg_ok = cfg_path.is_file() and "hooks = true" in cfg_path.read_text(encoding="utf-8", errors="replace")
    return hook_ok, cfg_ok, hooks_path, cfg_path


def _cmd_doctor(codex_dir: Path | None = None) -> int:
    target = codex_dir or codex_home()
    ok = True

    py_ok = sys.version_info >= (3, 11)
    print(f"[{'OK' if py_ok else 'FAIL'}] Python {sys.version.split()[0]} (>= 3.11 required)")
    ok = ok and py_ok

    hook_ok, cfg_ok, hooks_path, cfg_path = _check_codex_hooks(target)
    print(f"[{'OK' if hook_ok else 'FAIL'}] PreToolUse hook in {hooks_path}")
    ok = ok and hook_ok

    print(f"[{'OK' if cfg_ok else 'FAIL'}] [features] hooks = true in {cfg_path}")
    ok = ok and cfg_ok
    if hook_ok and cfg_ok:
        reviewed = hook_review_recorded(target)
        print(f"[{'OK' if reviewed else 'WARN'}] Hook review {'recorded' if reviewed else 'pending; open /hooks in Codex'}")

    agents_path = target / "AGENTS.md"
    agents_text = agents_path.read_text(encoding="utf-8", errors="replace") if agents_path.is_file() else ""
    agents_ok = "CODEX-FROSTBYTE:START" in agents_text or "FROSTBYTE.md" in agents_text
    print(f"[{'OK' if agents_ok else 'WARN'}] AGENTS.md has CodexFrostByte rules ({agents_path})")

    native_limit = None
    if cfg_path.is_file():
        try:
            parsed_cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            native_limit = parsed_cfg.get("model_auto_compact_token_limit")
        except tomllib.TOMLDecodeError:
            native_limit = None
    if native_limit is not None:
        if isinstance(native_limit, int) and not isinstance(native_limit, bool) and native_limit < 50_000:
            print(
                f"[WARN] Native auto-compact limit: {native_limit} tokens is too low and can cause "
                f"frequent compactions and cache misses; raise it with 'codex-frostbyte native-compact --limit 80000' ({cfg_path})"
            )
        else:
            print(f"[OK] Native auto-compact limit: {native_limit} tokens ({cfg_path})")
    else:
        print(f"[INFO] Native auto-compact limit not set (run 'codex-frostbyte native-compact --limit 80000')")

    mitmdump = shutil.which("mitmdump")
    print(f"[{'OK' if mitmdump else 'WARN'}] mitmdump on PATH ({mitmdump or 'not found'})")

    ca_cert = default_mitm_confdir() / "mitmproxy-ca-cert.pem"
    print(f"[{'OK' if ca_cert.is_file() else 'INFO'}] MITM CA cert ({ca_cert})")
    if os.name == "nt" and ca_cert.is_file():
        trusted = is_ca_cert_trusted_windows(ca_cert)
        msg = "trusted in Windows CurrentUser\\Root" if trusted else "not trusted in Windows CurrentUser\\Root (run 'codex-frostbyte trust-cert' for VS Code / Electron)"
        print(f"[{'OK' if trusted else 'WARN'}] MITM CA trust ({msg})")

    return 0 if ok else 1


def _cmd_status(
    codex_dir: Path | None = None,
    *,
    host: str = "127.0.0.1",
    ui_port: int = 8788,
    mitm_port: int = 8083,
) -> int:
    """Print live status of MITM proxy, Web Dashboard, CA cert, hooks, processes, and savings."""
    target = codex_dir or codex_home()
    mitm_online = _is_port_open("127.0.0.1", mitm_port)
    ui_online = _is_port_open(host, ui_port)
    ca_cert = default_mitm_confdir() / "mitmproxy-ca-cert.pem"
    hook_ok, cfg_ok, _hooks_path, _cfg_path = _check_codex_hooks(target)
    hooks_ready = hook_ok and cfg_ok
    hook_reviewed = hook_review_recorded(target) if hooks_ready else False
    cfg = Config.from_env()
    summary = summarize_ledger(cfg.ledger_path)
    activity = read_mitm_activity(cfg.ledger_path)
    codex_reqs = int(activity["total_codex_requests"])
    response_reqs = int(activity["responses_requests"])

    print(f"MITM Proxy     : [{'ONLINE' if mitm_online else 'OFFLINE'}] http://127.0.0.1:{mitm_port}")
    if mitm_online and response_reqs > 0:
        print(f"Codex MITM     : [CONNECTED] {response_reqs} Responses requests ({codex_reqs} host requests)")
    elif mitm_online and codex_reqs > 0:
        print(f"Codex MITM     : [WAITING] {codex_reqs} host requests, no Responses requests")
    else:
        print("Codex MITM     : [WAITING] no Codex MITM traffic recorded yet")
    print(f"Web Dashboard  : [{'ONLINE' if ui_online else 'OFFLINE'}] http://{host}:{ui_port}/")
    print(f"MITM CA Cert   : [{'OK' if ca_cert.is_file() else 'MISSING'}] {ca_cert}")
    if os.name == "nt" and ca_cert.is_file():
        trusted = is_ca_cert_trusted_windows(ca_cert)
        trust_msg = "trusted in Windows CurrentUser\\Root" if trusted else "not trusted (run 'codex-frostbyte trust-cert' for VS Code)"
        print(f"MITM CA Trust  : [{'OK' if trusted else 'WARN'}] {trust_msg}")
    hook_state = "OK" if hook_reviewed else ("REVIEW" if hooks_ready else "WARN")
    print(f"Codex Hooks    : [{hook_state}] {target}")
    if os.name == "nt":
        procs = [
            ("Codex Desktop", is_process_running("ChatGPT.exe")),
            ("Codex Server", is_process_running("codex.exe")),
            ("VS Code", is_process_running("Code.exe")),
        ]
        proc_str = ", ".join(f"{label}={'RUNNING' if up else 'stopped'}" for label, up in procs)
        print(f"Processes      : {proc_str}")
    print(f"Ledger Savings : {summary['events']} events, ~{summary['est_tokens_saved']:,} tokens saved")
    brief = _latest_session_brief(target / "sessions" if (target / "sessions").is_dir() else None)
    if brief is not None:
        q5 = brief["primary_used_percent"]
        q_lbl = f"{q5}% used" if q5 is not None else "n/a"
        print(
            f"Session Quota  : 5h={q_lbl}, compactions={brief['compactions']}, "
            f"session={brief['session_id']}"
        )
    return 0


def _cmd_trust_cert(check_only: bool = False) -> int:
    if os.name != "nt":
        print("[INFO] Windows CurrentUser\\Root trust only applies on Windows.")
        return 0
    mitm_dir = default_mitm_confdir()
    pem_path = mitm_dir / "mitmproxy-ca-cert.pem"
    if check_only:
        return 0 if (pem_path.is_file() and is_ca_cert_trusted_windows(pem_path)) else 1
    ok, msg = install_ca_cert_windows(mitm_dir)
    print(f"[{'OK' if ok else 'FAIL'}] {msg}")
    return 0 if ok else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = Config.from_env()
    mitm_port = args.mitm_port or cfg.mitm_port
    return run_supervisor(
        cfg,
        host=args.host,
        ui_port=args.port,
        mitm_port=mitm_port,
        open_browser=not args.no_browser,
    )


def _cmd_native_compact(args: argparse.Namespace) -> int:
    path = codex_home() / "config.toml"
    changed, backup = set_native_auto_compact_limit(path, args.limit)
    print(f"Codex native auto-compact: {_cmd_native_compact_status(changed)} at {args.limit} tokens")
    print(f"Config: {path}")
    if backup:
        print(f"Backup: {backup}")
    print("Restart Codex or start a new session to apply this setting.")
    return 0


def _cmd_native_compact_status(changed: bool) -> str:
    return "configured" if changed else "already configured"


def _cmd_handoff(args: argparse.Namespace) -> int:
    session_path = find_latest_session(session_id=args.session_id or None)
    if session_path is None:
        print("No Codex session rollout JSONL found under ~/.codex/sessions.", file=sys.stderr)
        return 1
    if args.json:
        telemetry = read_session_telemetry(session_path)
        payload = {
            "session_path": str(session_path),
            "telemetry": telemetry,
            "handoff": build_handoff_summary(session_path, max_chars=args.max_chars),
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    summary = build_handoff_summary(session_path, max_chars=args.max_chars)
    if args.copy and os.name == "nt":
        try:
            subprocess.run(["clip"], input=summary, text=True, check=True)
            print("[Copied handoff summary to Windows clipboard]\n", file=sys.stderr)
        except Exception as exc:
            print(f"[WARN] Could not copy to clipboard: {exc}", file=sys.stderr)
    print(summary)
    return 0


def _cmd_ab(args: argparse.Namespace) -> int:
    cfg = Config.from_env()
    action = args.ab_action
    if action == "record":
        try:
            entry = record_experiment(
                cfg.ledger_path,
                label=args.label,
                task_id=args.task or "",
                session_id=args.session_id or "",
                quota_delta_percent=args.quota_delta,
                notes=args.notes or "",
            )
        except (FileNotFoundError, ValueError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        print(
            f"Recorded {entry['label']} run {entry['run_id']} "
            f"(session={entry['session_id'] or 'none'}, in={entry['input_tokens']:,}, "
            f"uncached={entry['uncached_input_tokens']:,}, out={entry['output_tokens']:,}, "
            f"cache={entry['cache_hit_percent']}%, 5h_quota={entry['quota_used_percent']})"
        )
        return 0
    if action == "clear":
        clear_experiments(cfg.ledger_path)
        print("Cleared recorded A/B experiments.")
        return 0

    summary = summarize_experiments(cfg.ledger_path)
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    if summary["total_runs"] == 0:
        print("No A/B experiment runs recorded yet.")
        return 0
    print(f"A/B Experiments ({summary['total_runs']} total runs):")
    for label, stats in summary["groups"].items():
        q_delta = f"{stats['avg_quota_delta_percent']}%" if stats["avg_quota_delta_percent"] is not None else "n/a"
        print(
            f"  {label:<10} runs={stats['runs']} avg_in={stats['avg_input_tokens']:,} "
            f"avg_uncached={stats['avg_uncached_input_tokens']:,} cache={stats['avg_cache_hit_percent']}% "
            f"avg_out={stats['avg_output_tokens']:,} compactions={stats['avg_compactions']} "
            f"avg_quota_delta={q_delta}"
        )
    comp = summary.get("comparison") or {}
    if comp:
        print("Treatment vs Baseline:")
        print(
            f"  input={comp.get('input_tokens_delta_percent')}% "
            f"uncached={comp.get('uncached_input_tokens_delta_percent')}% "
            f"output={comp.get('output_tokens_delta_percent')}% "
            f"cache_pts={comp.get('cache_hit_delta_points')} "
            f"quota_delta={comp.get('quota_delta_percent_change')}%"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = argparse.ArgumentParser(prog="codex-frostbyte")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    sub.add_parser("hook", help="Handle Codex PreToolUse stdin/stdout JSON hook")

    p_exec = sub.add_parser("exec", help="Execute a command and condense output")
    p_exec.add_argument("--b64", default="", help="Base64-encoded command")
    p_exec.add_argument("--sid", default="", help="Session ID")
    p_exec.add_argument("command", nargs=argparse.REMAINDER)

    p_bypass = sub.add_parser("bypass", help="Execute a command without condensing")
    p_bypass.add_argument("command", nargs=argparse.REMAINDER)

    p_install = sub.add_parser("install", help="Install CodexFrostByte into ~/.codex")
    p_install.add_argument(
        "--native-compact-limit",
        type=int,
        default=80_000,
        help="Set model_auto_compact_token_limit if unset (default: 80000, 0 to skip)",
    )
    sub.add_parser("uninstall", help="Remove CodexFrostByte from ~/.codex")
    sub.add_parser("doctor", help="Check CodexFrostByte installation and MITM readiness")
    sub.add_parser("stats", help="Show token savings summary")

    p_status = sub.add_parser("status", help="Show live MITM, Dashboard, CA cert, hooks, and process status")
    p_status.add_argument("--host", default="127.0.0.1", help="Dashboard host (default: 127.0.0.1)")
    p_status.add_argument("--port", type=int, default=8788, help="Dashboard port (default: 8788)")
    p_status.add_argument("--mitm-port", type=int, default=8083, help="MITM proxy port (default: 8083)")

    p_trust = sub.add_parser("trust-cert", help="Install MITM CA cert into Windows CurrentUser\\Root store")
    p_trust.add_argument("--check", action="store_true", help="Exit 0 if trusted, 1 otherwise")

    p_serve = sub.add_parser("serve", help="Run MITM proxy + Web Dashboard in single console")
    p_serve.add_argument("--host", default="127.0.0.1", help="Dashboard listen host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8788, help="Dashboard listen port (default: 8788)")
    p_serve.add_argument("--mitm-port", type=int, default=8083, help="MITM proxy listen port (default: 8083)")
    p_serve.add_argument("--no-browser", action="store_true", help="Do not open dashboard in browser")

    p_native = sub.add_parser("native-compact", help="Configure Codex's native auto-compaction")
    p_native.add_argument("--limit", type=int, default=80_000, help="Token limit (default: 80000)")

    p_handoff = sub.add_parser("handoff", help="Generate compact handoff summary from latest Codex session")
    p_handoff.add_argument("--session-id", default="", help="Specific session ID prefix/substring")
    p_handoff.add_argument("--max-chars", type=int, default=1800, help="Max summary characters (default: 1800)")
    p_handoff.add_argument("--json", action="store_true", help="Emit JSON telemetry + handoff summary")
    p_handoff.add_argument("--copy", action="store_true", help="Copy handoff summary to Windows clipboard")

    p_ab = sub.add_parser("ab", help="Record and compare baseline vs treatment A/B runs")
    ab_sub = p_ab.add_subparsers(dest="ab_action", required=True)
    p_ab_rec = ab_sub.add_parser("record", help="Snapshot a session as baseline or treatment")
    p_ab_rec.add_argument("--label", required=True, choices=["baseline", "treatment"], help="Experiment cohort")
    p_ab_rec.add_argument("--task", default="", help="Optional task identifier to pair runs")
    p_ab_rec.add_argument("--session-id", default="", help="Codex session ID (defaults to latest session)")
    p_ab_rec.add_argument("--quota-delta", type=float, default=None, help="Optional measured 5h quota % delta")
    p_ab_rec.add_argument("--notes", default="", help="Optional note for this run")
    p_ab_rep = ab_sub.add_parser("report", help="Show A/B comparison summary")
    p_ab_rep.add_argument("--json", action="store_true", help="Emit JSON report")
    ab_sub.add_parser("clear", help="Delete recorded A/B runs")

    args = parser.parse_args(argv)
    if args.subcommand == "hook":
        return _cmd_hook()
    if args.subcommand == "exec":
        return _cmd_exec(args)
    if args.subcommand == "bypass":
        return _cmd_bypass(args)
    if args.subcommand == "install":
        return _cmd_install(args.native_compact_limit)
    if args.subcommand == "uninstall":
        return _cmd_uninstall()
    if args.subcommand == "doctor":
        return _cmd_doctor()
    if args.subcommand == "stats":
        return _cmd_stats()
    if args.subcommand == "status":
        return _cmd_status(host=args.host, ui_port=args.port, mitm_port=args.mitm_port)
    if args.subcommand == "trust-cert":
        return _cmd_trust_cert(check_only=args.check)
    if args.subcommand == "serve":
        return _cmd_serve(args)
    if args.subcommand == "native-compact":
        return _cmd_native_compact(args)
    if args.subcommand == "handoff":
        return _cmd_handoff(args)
    if args.subcommand == "ab":
        return _cmd_ab(args)
    return 1
