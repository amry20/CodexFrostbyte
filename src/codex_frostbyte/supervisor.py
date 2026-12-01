"""Single-window supervisor for CodexFrostByte (MITM proxy + Web UI).

On Windows, child processes (such as mitmdump) are attached to a Job Object
configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE so closing the single
console window (X button or Ctrl+C) terminates all background processes cleanly.
"""

from __future__ import annotations

import atexit
import base64
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
from threading import Event, Thread
import time
import webbrowser
from http.server import ThreadingHTTPServer

from .config import Config
from .dashboard import _is_port_open, make_handler

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_CREATE_NO_WINDOW = 0x08000000
MITM_ALLOW_HOSTS_REGEX = r"(^|\.)(openai|chatgpt)\.com(:\d+)?$"
MITM_ALLOW_HOSTS_REGEX = r"(^|\.)(openai|chatgpt)\.com(:\d+)?$"


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def create_kill_on_close_job() -> int | None:
    """Create an anonymous Windows Job Object that kills assigned children on handle close."""
    if os.name != "nt":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            kernel32.CloseHandle(job)
            return None
        return int(job)
    except Exception:
        return None


def assign_process_to_job(job_handle: int | None, proc: subprocess.Popen[bytes] | subprocess.Popen[str]) -> bool:
    """Assign a child Popen process to the Windows Job Object."""
    if os.name != "nt" or not job_handle:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle:
            return False
        return bool(kernel32.AssignProcessToJobObject(wintypes.HANDLE(job_handle), wintypes.HANDLE(int(proc_handle))))
    except Exception:
        return False


def close_job_handle(job_handle: int | None) -> None:
    if os.name == "nt" and job_handle:
        try:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(job_handle))
        except Exception:
            pass


def default_mitm_confdir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "codex-frostbyte" / "mitm"
    return Path.home() / ".local" / "share" / "codex-frostbyte" / "mitm"


def _default_mitm_addon() -> Path:
    return Path(__file__).resolve().parent / "mitm_addon.py"


def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def is_process_running(exe_name: str) -> bool:
    """Return True if a Windows process with `exe_name` is currently running."""
    if os.name != "nt":
        return False
    try:
        res = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/NH"],
            capture_output=True,
            text=True,
            creationflags=_CREATE_NO_WINDOW,
            timeout=3,
        )
        return exe_name.lower() in (res.stdout or "").lower()
    except Exception:
        return False


def cert_sha1_thumbprint(pem_path: Path) -> str | None:
    """Return lowercase SHA-1 hex thumbprint of the first certificate in `pem_path`."""
    try:
        raw = pem_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(
        r"-----BEGIN CERTIFICATE-----\s*(.*?)\s*-----END CERTIFICATE-----",
        raw,
        flags=re.DOTALL,
    )
    if not m:
        return None
    b64 = re.sub(r"\s+", "", m.group(1))
    if not b64:
        return None
    try:
        der = base64.b64decode(b64, validate=True)
    except Exception:
        return None
    if not der:
        return None
    return hashlib.sha1(der).hexdigest().lower()


def is_ca_cert_trusted_windows(pem_path: Path) -> bool:
    """Return True if `pem_path` is installed in Windows CurrentUser\\Root store."""
    if os.name != "nt":
        return False
    thumb = cert_sha1_thumbprint(pem_path)
    if not thumb:
        return False
    try:
        res = subprocess.run(
            ["certutil", "-user", "-store", "Root"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
            timeout=5,
        )
        normalized = re.sub(r"\s+", "", res.stdout or "").lower()
        return thumb in normalized
    except Exception:
        return False


def install_ca_cert_windows(mitm_dir: Path) -> tuple[bool, str]:
    """Install the CodexFrostByte MITM CA cert into Windows CurrentUser\\Root."""
    if os.name != "nt":
        return False, "Windows-only operation."
    pem = mitm_dir / "mitmproxy-ca-cert.pem"
    cer = mitm_dir / "mitmproxy-ca-cert.cer"
    cert_path = cer if cer.is_file() else pem
    if not cert_path.is_file():
        return False, "CA cert not found; run Start-CodexFrostByte.bat first."
    if pem.is_file() and is_ca_cert_trusted_windows(pem):
        return True, "Already trusted in Windows CurrentUser\\Root."
    try:
        res = subprocess.run(
            ["certutil", "-user", "-addstore", "Root", str(cert_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if pem.is_file() and is_ca_cert_trusted_windows(pem):
            return True, f"Installed and trusted {cert_path.name} in Windows CurrentUser\\Root."
        detail = (res.stderr or res.stdout or "").strip()
        return False, f"certutil exited with {res.returncode}: {detail}" if detail else f"certutil exited with {res.returncode}"
    except Exception as exc:
        return False, f"Failed to run certutil: {exc}"


def cert_sha1_thumbprint(pem_path: Path) -> str | None:
    """Return lowercase SHA-1 hex thumbprint of a PEM-encoded X.509 certificate."""
    if not pem_path.is_file():
        return None
    try:
        text = pem_path.read_text(encoding="utf-8", errors="replace")
        m = re.search(
            r"-----BEGIN CERTIFICATE-----\s*(.*?)\s*-----END CERTIFICATE-----",
            text,
            re.DOTALL,
        )
        if not m:
            return None
        b64 = re.sub(r"\s+", "", m.group(1))
        der = base64.b64decode(b64, validate=True)
        return hashlib.sha1(der).hexdigest().lower()
    except Exception:
        return None


def is_ca_cert_trusted_windows(pem_path: Path) -> bool:
    """Return True if `pem_path` is trusted in Windows CurrentUser\\Root store."""
    if os.name != "nt":
        return False
    thumb = cert_sha1_thumbprint(pem_path)
    if not thumb:
        return False
    try:
        res = subprocess.run(
            ["certutil", "-user", "-store", "Root"],
            capture_output=True,
            text=True,
            creationflags=_CREATE_NO_WINDOW,
            timeout=5,
        )
        normalized = re.sub(r"\s+", "", res.stdout or "").lower()
        return thumb in normalized
    except Exception:
        return False


def install_ca_cert_windows(mitm_dir: Path) -> tuple[bool, str]:
    """Install mitmproxy CA certificate into Windows CurrentUser\\Root store."""
    if os.name != "nt":
        return False, "Windows CurrentUser\\Root trust only applies on Windows."
    pem_path = mitm_dir / "mitmproxy-ca-cert.pem"
    cer_path = mitm_dir / "mitmproxy-ca-cert.cer"
    cert_path = cer_path if cer_path.is_file() else pem_path
    if not cert_path.is_file():
        return False, "CA cert not found; run Start-CodexFrostByte.bat first."
    if pem_path.is_file() and is_ca_cert_trusted_windows(pem_path):
        return True, "Already trusted in Windows CurrentUser\\Root."
    try:
        res = subprocess.run(
            ["certutil", "-user", "-addstore", "Root", str(cert_path)],
            timeout=60,
        )
        if res.returncode != 0:
            return False, f"certutil exited with code {res.returncode}."
    except Exception as exc:
        return False, f"Failed to run certutil: {exc}"
    if pem_path.is_file() and is_ca_cert_trusted_windows(pem_path):
        return True, "Trusted in Windows CurrentUser\\Root."
    return False, "Certificate was not confirmed in Windows CurrentUser\\Root."


def run_supervisor(
    config: Config,
    *,
    host: str = "127.0.0.1",
    ui_port: int = 8788,
    mitm_port: int = 8083,
    confdir: Path | None = None,
    addon_path: Path | None = None,
    open_browser: bool = True,
) -> int:
    """Run MITM proxy + Web UI in a single foreground console window."""
    stop_event = Event()
    mitm_dir = confdir or default_mitm_confdir()
    addon = addon_path or _default_mitm_addon()
    ca_cert = mitm_dir / "mitmproxy-ca-cert.pem"
    job_handle = create_kill_on_close_job()

    mitm_proc: subprocess.Popen[bytes] | None = None
    ui_server: ThreadingHTTPServer | None = None
    ui_thread: Thread | None = None
    ctrl_handler_ref = None

    def _request_stop(*_args: object) -> None:
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _request_stop)
            except Exception:
                pass

    if os.name == "nt":
        try:
            handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def _console_ctrl(ctrl_type: int) -> bool:
                if ctrl_type in (0, 1, 2, 5, 6):  # CTRL_C, CTRL_BREAK, CTRL_CLOSE, LOGOFF, SHUTDOWN
                    stop_event.set()
                    _terminate_proc(mitm_proc)
                    if ui_server is not None:
                        try:
                            ui_server.shutdown()
                        except Exception:
                            pass
                    close_job_handle(job_handle)
                    return True
                return False

            ctrl_handler_ref = handler_type(_console_ctrl)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(ctrl_handler_ref, True)
        except Exception:
            ctrl_handler_ref = None

    def _cleanup() -> None:
        _terminate_proc(mitm_proc)
        if ui_server is not None:
            try:
                ui_server.shutdown()
                ui_server.server_close()
            except Exception:
                pass
        close_job_handle(job_handle)

    atexit.register(_cleanup)

    print("=== CodexFrostByte Single-Window Supervisor ===", flush=True)

    try:
        # 1. Start MITM Proxy (hidden, bound to Job Object)
        if _is_port_open("127.0.0.1", mitm_port):
            print(f"[OK] MITM Proxy already listening on 127.0.0.1:{mitm_port}", flush=True)
        else:
            mitmdump = shutil.which("mitmdump")
            if not mitmdump:
                print("[WARN] mitmdump not found on PATH; skipping MITM proxy.", flush=True)
            elif not addon.is_file():
                print(f"[WARN] MITM addon not found at {addon}; skipping MITM proxy.", flush=True)
            else:
                mitm_dir.mkdir(parents=True, exist_ok=True)
                cmd = [
                    mitmdump,
                    "--listen-host",
                    "127.0.0.1",
                    "--listen-port",
                    str(mitm_port),
                    "--set",
                    f"confdir={mitm_dir}",
                    "--set",
                    "connection_strategy=lazy",
                    "--allow-hosts",
                    MITM_ALLOW_HOSTS_REGEX,
                    "-s",
                    str(addon),
                    "-q",
                ]
                kwargs: dict[str, object] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = _CREATE_NO_WINDOW
                mitm_proc = subprocess.Popen(cmd, **kwargs)  # type: ignore[arg-type]
                assign_process_to_job(job_handle, mitm_proc)
                for _ in range(25):
                    if _is_port_open("127.0.0.1", mitm_port, timeout=0.15) or mitm_proc.poll() is not None:
                        break
                    time.sleep(0.15)
                if mitm_proc.poll() is None and not ca_cert.is_file():
                    for _ in range(10):
                        if ca_cert.is_file() or mitm_proc.poll() is not None:
                            break
                        time.sleep(0.15)
                if mitm_proc.poll() is not None:
                    print(f"[ERR] MITM Proxy exited early with code {mitm_proc.returncode}", flush=True)
                elif _is_port_open("127.0.0.1", mitm_port):
                    print(f"[OK] MITM Proxy started on http://127.0.0.1:{mitm_port}", flush=True)
                else:
                    print(f"[WARN] MITM Proxy spawned (PID {mitm_proc.pid}) but port :{mitm_port} not ready yet.", flush=True)

        # 2. Start Web Dashboard in-process (guard against port already in use)
        url = f"http://{host}:{ui_port}/"
        if _is_port_open(host, ui_port):
            print(f"[OK] Web Dashboard already listening at {url}", flush=True)
        else:
            handler = make_handler(config, mitm_port=mitm_port)
            ui_server = ThreadingHTTPServer((host, ui_port), handler)
            ui_thread = Thread(target=ui_server.serve_forever, daemon=True)
            ui_thread.start()
            url = f"http://{host}:{ui_server.server_port}/"
            print(f"[OK] Web Dashboard running at {url}", flush=True)

        mitm_online = _is_port_open("127.0.0.1", mitm_port)
        cert_status = "OK" if ca_cert.is_file() else "PENDING"
        print("=" * 60, flush=True)
        print(" CodexFrostByte Monitor & MITM Proxy", flush=True)
        print("=" * 60, flush=True)
        print(f" Dashboard : {url}", flush=True)
        print(f" MITM Proxy: http://127.0.0.1:{mitm_port} ({'running' if mitm_online else 'offline'})", flush=True)
        print(f" CA Cert   : {ca_cert} [{cert_status}]", flush=True)
        print(f" Proxy Env : HTTPS_PROXY=http://127.0.0.1:{mitm_port}", flush=True)
        print(" Press Ctrl+C or close this window to stop all services.", flush=True)
        print("=" * 60, flush=True)

        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass

        while not stop_event.is_set():
            if mitm_proc is not None and mitm_proc.poll() is not None:
                print(f"[WARN] MITM Proxy stopped (code {mitm_proc.returncode}).", flush=True)
                mitm_proc = None
            stop_event.wait(0.5)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        _cleanup()
        if os.name == "nt" and ctrl_handler_ref is not None:
            try:
                ctypes.windll.kernel32.SetConsoleCtrlHandler(ctrl_handler_ref, False)
            except Exception:
                pass
    return 0
