"""Toggle the OFManager Local AI proxy on and off without touching the system proxy."""

from __future__ import annotations

import argparse
import atexit
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def prepare_home() -> tuple[Path, Path]:
    """Choose a writable data dir and, when packaged, unpack bundled files into it."""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        bundle = Path(getattr(sys, "_MEIPASS", exe_dir))
        portable = (exe_dir / "config.json").is_file() or (exe_dir / "portable").is_file()
        if portable:
            home = exe_dir
        else:
            appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
            home = appdata / "OFManagerLocalAI"
        home.mkdir(parents=True, exist_ok=True)
    else:
        exe_dir = Path(__file__).resolve().parent
        bundle = exe_dir
        home = exe_dir
    os.environ["OFM_LOCAL_AI_HOME"] = str(home)
    # Keep a working copy of addon.py next to config.json so mitmdump can load it.
    bundled_addon = bundle / "addon.py"
    target_addon = home / "addon.py"
    if bundled_addon.is_file():
        if (not target_addon.exists()) or (bundled_addon.stat().st_mtime > target_addon.stat().st_mtime + 1):
            try:
                shutil.copy2(bundled_addon, target_addon)
            except OSError:
                if not target_addon.exists():
                    raise
    default_cfg = bundle / "config.default.json"
    if default_cfg.is_file() and not (home / "config.json").exists():
        try:
            shutil.copy2(default_cfg, home / "config.json")
        except OSError:
            pass
    return home, bundle


HOME, BUNDLE_DIR = prepare_home()
ROOT = HOME
CONFIG_PATH = HOME / "config.json"
PID_PATH = HOME / "proxy.pid"

if str(HOME) not in sys.path:
    sys.path.insert(0, str(HOME))
if not getattr(sys, "frozen", False) and str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import addon  # noqa: E402


CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def load_config() -> dict[str, Any]:
    return addon.load_config(CONFIG_PATH)


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    config = load_config()
    config.update(updates)
    addon.atomic_write_json(CONFIG_PATH, config)
    return config


def proxy_url(config: dict[str, Any] | None = None) -> str:
    config = config or load_config()
    host = str(config.get("proxy_host") or "127.0.0.1")
    port = int(config.get("proxy_port") or 8899)
    return f"http://{host}:{port}"


def pid_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        # If OpenProcess failed because the PID exists but access was denied,
        # still treat it as running.
        if kernel32.GetLastError() in {5, 87}:
            # 5 = access denied; 87 can also appear for stale PIDs, so fall through.
            pass
    except Exception:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
    except Exception:
        return False


def read_pid() -> int | None:
    try:
        text = PID_PATH.read_text(encoding="utf-8").strip()
        pid = int(text)
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def write_pid(pid: int) -> None:
    PID_PATH.write_text(str(pid), encoding="utf-8")


def clear_pid() -> None:
    try:
        PID_PATH.unlink()
    except OSError:
        pass


def process_command_line(pid: int) -> str:
    if os.name != "nt":
        return ""
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        return (completed.stdout or "").strip()
    except Exception:
        return ""


def is_our_mitmdump(pid: int) -> bool:
    if not pid_is_running(pid):
        return False
    command = process_command_line(pid).lower()
    if not command:
        return True
    return "mitmdump" in command and "addon.py" in command


def find_existing_mitmdump(config: dict[str, Any]) -> int | None:
    pid = read_pid()
    if pid and is_our_mitmdump(pid):
        return pid
    if os.name != "nt":
        return None
    port = int(config.get("proxy_port") or 8899)
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='mitmdump.exe'\" | "
                "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        raw = (completed.stdout or "").strip()
        if not raw:
            return None
        data = json.loads(raw)
        items = data if isinstance(data, list) else [data]
        for item in items:
            command = str(item.get("CommandLine") or "").lower()
            if "addon.py" in command and str(port) in command:
                return int(item["ProcessId"])
    except Exception:
        return None
    return None


def _mitmdump_exe(root: Path) -> Path:
    return root / "bin" / "mitmdump.exe"


def bundled_mitmdump() -> Path | None:
    candidates = [
        HOME / "runtime" / "mitmproxy" / "bin" / "mitmdump.exe",
        BUNDLE_DIR / "mitmproxy" / "bin" / "mitmdump.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "mitmproxy" / "bin" / "mitmdump.exe",
        Path(str(load_config().get("mitmdump_exe") or "")),
    ]
    for path in candidates:
        if path and path.exists():
            return path
    return None


def ensure_mitmproxy_runtime() -> Path:
    """Return mitmdump.exe from a writable local folder, not the install/NAS path.

    The bundled runtime is copied into %APPDATA%\\OFManagerLocalAI\\runtime (or the
    portable home) so the app folder is not locked and UNC/mapped-drive launches work.
    """
    bundled = BUNDLE_DIR / "mitmproxy"
    persisted = HOME / "runtime" / "mitmproxy"
    official = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "mitmproxy"
    configured = Path(str(load_config().get("mitmdump_exe") or ""))

    if bundled.is_dir() and _mitmdump_exe(bundled).exists():
        try:
            persisted.parent.mkdir(parents=True, exist_ok=True)
            bundled_exe = _mitmdump_exe(bundled)
            persisted_exe = _mitmdump_exe(persisted)
            stale = (not persisted_exe.exists()) or (bundled_exe.stat().st_mtime > persisted_exe.stat().st_mtime + 1)
            if stale:
                shutil.copytree(bundled, persisted, dirs_exist_ok=True)
        except OSError:
            pass
        if _mitmdump_exe(persisted).exists():
            return _mitmdump_exe(persisted)
        return _mitmdump_exe(bundled)

    if _mitmdump_exe(persisted).exists():
        return _mitmdump_exe(persisted)
    if official.is_dir() and _mitmdump_exe(official).exists():
        return _mitmdump_exe(official)
    if configured.exists():
        return configured
    raise FileNotFoundError(
        "mitmdump was not found. Install mitmproxy or use the packaged OFManager Local AI app."
    )


def mitm_confdir() -> Path:
    path = HOME / "mitmproxy-ca"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cert_file() -> Path | None:
    """Return this app's mitmproxy CA file from our own confdir only.

    Do not fall back to the user-profile .mitmproxy folder: that cert
    filename contains 'mitmproxy-ca-cert', so a naive substring check would
    treat the official mitmproxy CA as ours while bundled mitmdump signs
    with a different, untrusted CA.
    """
    conf = mitm_confdir()
    for name in ("mitmproxy-ca-cert.cer", "mitmproxy-ca-cert.pem"):
        candidate = conf / name
        if candidate.is_file():
            return candidate
    return None


def proxy_is_listening(host: str, port: int, timeout: float = 8.0) -> bool:
    """Return True once TCP connect to host:port succeeds, or False on timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.4):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def _generate_mitm_ca(mitmdump: Path) -> Path | None:
    """Start a short-lived mitmdump so it writes a CA into our confdir."""
    port = 18999
    flags = CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen(
        [
            str(mitmdump),
            "-p",
            str(port),
            "--listen-host",
            "127.0.0.1",
            "--set",
            f"confdir={mitm_confdir()}",
            "-q",
        ],
        cwd=str(HOME),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    try:
        for _ in range(40):
            cert = _cert_file()
            if cert is not None:
                return cert
            if process.poll() is not None:
                break
            time.sleep(0.25)
        return _cert_file()
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except Exception:
                process.kill()


def _cert_thumbprint(cer_path: Path) -> str:
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f"(New-Object System.Security.Cryptography.X509Certificates.X509Certificate2('{cer_path}')).Thumbprint",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return (completed.stdout or "").strip().upper()


def _root_store_has_thumbprint(thumbprint: str) -> bool:
    if not thumbprint:
        return False
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            rf"@(Get-ChildItem Cert:\CurrentUser\Root | Where-Object {{ $_.Thumbprint -eq '{thumbprint}' }}).Count",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return (completed.stdout or "").strip() not in {"", "0"}


def ensure_mitm_certificate() -> str:
    """Make sure THIS app's mitmproxy CA exists and is trusted for this Windows user.

    Returns a short status: 'already-trusted', 'installed', or 'skipped'.
    Raises if the CA cannot be trusted, so callers must not point OFManager at the proxy.
    """
    if os.name != "nt":
        return "skipped"
    mitmdump = ensure_mitmproxy_runtime()
    cert = _cert_file()
    if cert is None:
        cert = _generate_mitm_ca(mitmdump)
    if cert is None:
        raise RuntimeError("Couldn't create the mitmproxy certificate used to intercept OFManager traffic.")
    cer = cert
    if cert.suffix.lower() == ".pem":
        # certutil prefers a .cer; mitmproxy writes both after a successful start.
        sibling = cert.with_suffix(".cer")
        if sibling.exists():
            cer = sibling
    thumbprint = _cert_thumbprint(cer)
    if thumbprint and _root_store_has_thumbprint(thumbprint):
        return "already-trusted"
    # Do not hide this process: Windows shows a one-time trust confirmation dialog.
    added = subprocess.run(
        ["certutil", "-user", "-addstore", "Root", str(cer)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if added.returncode == 0 and thumbprint and _root_store_has_thumbprint(thumbprint):
        addon.safe_log("mitmproxy CA installed into CurrentUser Root")
        return "installed"
    detail = (added.stderr or added.stdout or "").strip().splitlines()
    hint = detail[-1] if detail else f"certutil exit {added.returncode}"
    raise RuntimeError(
        "Windows needs to trust this app's mitmproxy certificate once so OFManager can use the local proxy. "
        "Accept the certificate dialog if it appears, then press Turn ON again. "
        f"({hint})"
    )


def start_proxy() -> int:
    config = load_config()
    host = str(config.get("proxy_host") or "127.0.0.1")
    port = int(config.get("proxy_port") or 8899)
    ensure_mitm_certificate()
    existing = find_existing_mitmdump(config)
    if existing:
        if not proxy_is_listening(host, port, timeout=3.0):
            raise RuntimeError(
                f"mitmdump is running (pid {existing}) but {host}:{port} is not accepting connections. "
                "Press Turn OFF, then Turn ON again."
            )
        write_pid(existing)
        return existing
    mitmdump = ensure_mitmproxy_runtime()
    addon_script = HOME / "addon.py"
    if not addon_script.exists():
        addon_script = Path(__file__).resolve().parent / "addon.py"
    log_path = HOME / "mitmdump-start.log"
    command = [
        str(mitmdump),
        "-p",
        str(port),
        "-s",
        str(addon_script),
        "--allow-hosts",
        r"svc\.ofmanager\.com",
        "--set",
        f"confdir={mitm_confdir()}",
        "-q",
    ]
    flags = CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    env = os.environ.copy()
    env["OFM_LOCAL_AI_HOME"] = str(HOME)
    log_handle = open(log_path, "w", encoding="utf-8")
    try:
        process = subprocess.Popen(
            command,
            cwd=str(HOME),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=True,
            env=env,
        )
    finally:
        log_handle.close()
    if not proxy_is_listening(host, port, timeout=10.0):
        exit_code = process.poll()
        if exit_code is not None:
            raise RuntimeError(
                f"mitmdump exited before listening on {host}:{port} (exit {exit_code}). "
                f"Check {log_path} and that the port is free."
            )
        try:
            process.kill()
        except OSError:
            pass
        raise RuntimeError(
            f"mitmdump started but {host}:{port} is not listening. "
            f"OFManager was not pointed at the proxy. Check {log_path}."
        )
    write_pid(process.pid)
    addon.safe_log(f"mitmdump started pid={process.pid} port={port}")
    return process.pid


def stop_proxy() -> bool:
    config = load_config()
    pid = find_existing_mitmdump(config)
    if not pid:
        clear_pid()
        return False
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    for _ in range(10):
        if not pid_is_running(pid):
            break
        time.sleep(0.2)
    clear_pid()
    addon.safe_log("mitmdump stopped")
    return True


def ofmanager_pids() -> list[int]:
    if os.name != "nt":
        return []
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-Process -Name OFManager -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id",
            ],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        pids = []
        for line in (completed.stdout or "").splitlines():
            line = line.strip()
            if line.isdigit():
                pids.append(int(line))
        return pids
    except Exception:
        return []


def close_ofmanager(timeout: float = 8.0) -> bool:
    pids = ofmanager_pids()
    if not pids:
        return False
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/IM", "OFManager.exe"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not ofmanager_pids():
            return True
        time.sleep(0.3)
    if os.name == "nt" and ofmanager_pids():
        subprocess.run(
            ["taskkill", "/IM", "OFManager.exe", "/F"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        time.sleep(0.5)
    return True


def launch_ofmanager(with_proxy: bool) -> None:
    config = load_config()
    default_ofm = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "Programs" / "OFManager" / "OFManager.exe"
    exe = Path(str(config.get("ofmanager_exe") or default_ofm))
    if not exe.exists():
        raise FileNotFoundError(f"OFManager not found at {exe}")
    args = [str(exe)]
    if with_proxy:
        args.append(f"--proxy-server={proxy_url(config)}")
    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    subprocess.Popen(
        args,
        cwd=str(exe.parent),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )


def restart_ofmanager(with_proxy: bool, launch_if_closed: bool = True) -> str:
    was_running = bool(ofmanager_pids())
    if was_running:
        close_ofmanager()
    if was_running or launch_if_closed:
        launch_ofmanager(with_proxy)
        return "relaunched" if was_running else "launched"
    return "left stopped"


def lm_studio_status(config: dict[str, Any] | None = None) -> dict[str, Any]:
    config = config or load_config()
    base = addon.lm_studio_base_url(config)
    result = {
        "reachable": False,
        "model": None,
        "error": None,
        "url": base,
        "display_url": addon.display_server_url(base),
        "server_mode": config.get("server_mode") or "local",
    }
    # Prefer a currently loaded model when the native API is available.
    api_root = base[:-3] if base.endswith("/v1") else base
    try:
        native = addon.http_json(f"{api_root}/api/v0/models", timeout=3, config=config)
        result["reachable"] = True
        models = native.get("data") if isinstance(native, dict) else None
        if isinstance(models, list):
            for item in models:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                if str(item.get("state") or "").lower() == "loaded" and str(item.get("type") or "") != "embeddings":
                    result["model"] = str(item["id"])
                    break
    except Exception:
        pass
    if result["reachable"] and result["model"]:
        return result
    try:
        payload = addon.http_json(f"{base}/models", timeout=3, config=config)
        result["reachable"] = True
        if not result["model"]:
            models = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(models, list):
                for item in models:
                    if isinstance(item, dict) and item.get("id") and "embed" not in str(item.get("id")).lower():
                        result["model"] = str(item["id"])
                        break
    except Exception as exc:
        if not result["reachable"]:
            result["error"] = type(exc).__name__
    return result


def proxy_status() -> dict[str, Any]:
    config = load_config()
    pid = find_existing_mitmdump(config)
    lm = lm_studio_status(config)
    return {
        "running": bool(pid),
        "pid": pid,
        "mode": config.get("mode") or "fallback",
        "server_mode": config.get("server_mode") or "local",
        "lm_studio_url": addon.lm_studio_base_url(config),
        "remote_server_url": config.get("remote_server_url") or "",
        "proxy": proxy_url(config),
        "ofmanager_running": bool(ofmanager_pids()),
        "lm_studio": lm,
    }


def turn_on() -> dict[str, Any]:
    config = load_config()
    host = str(config.get("proxy_host") or "127.0.0.1")
    port = int(config.get("proxy_port") or 8899)
    try:
        pid = start_proxy()
    except Exception:
        # Leave OFManager untouched — never point it at a proxy that failed to start.
        raise
    if not proxy_is_listening(host, port, timeout=2.0):
        stop_proxy()
        raise RuntimeError(
            f"The local proxy is not listening on {host}:{port}, so OFManager was not restarted with a proxy. "
            "Check that mitmdump can start, then press Turn ON again."
        )
    action = restart_ofmanager(with_proxy=True, launch_if_closed=True)
    return {"ok": True, "pid": pid, "ofmanager": action, "status": proxy_status()}


def turn_off() -> dict[str, Any]:
    was_running = bool(ofmanager_pids())
    stopped = stop_proxy()
    action = "left stopped"
    if was_running:
        action = restart_ofmanager(with_proxy=False, launch_if_closed=True)
    return {"ok": True, "stopped": stopped, "ofmanager": action, "status": proxy_status()}


_quit_cleanup_state = {"done": False, "handlers": False}


def reset_quit_cleanup_state() -> None:
    """Test helper: allow shutdown_proxy_on_quit to run again."""
    _quit_cleanup_state["done"] = False


def shutdown_proxy_on_quit() -> dict[str, Any]:
    """Stop the local proxy when this app exits, and un-proxy OFManager if needed.

    If the proxy is already off, OFManager is left untouched. Safe to call
    more than once (WM_DELETE_WINDOW, atexit, and signals may all fire).
    """
    if _quit_cleanup_state["done"]:
        return {"ok": True, "stopped": False, "ofmanager": "already cleaned", "skipped": True}
    _quit_cleanup_state["done"] = True
    try:
        if not find_existing_mitmdump(load_config()):
            addon.safe_log("quit cleanup: proxy already off, leaving OFManager as-is")
            return {"ok": True, "stopped": False, "ofmanager": "left as-is", "skipped": True}
        result = turn_off()
        addon.safe_log("quit cleanup: proxy stopped")
        return result
    except Exception as exc:
        addon.safe_log(f"quit cleanup failed: {type(exc).__name__}")
        raise


def install_quit_cleanup_handlers(on_signal=None) -> None:
    """Register atexit and SIGINT/SIGTERM hooks. GUI-only — not used for CLI on/off."""
    atexit.register(shutdown_proxy_on_quit)
    if _quit_cleanup_state["handlers"]:
        return
    _quit_cleanup_state["handlers"] = True

    def _handle(signum, _frame) -> None:
        try:
            if on_signal is not None:
                on_signal()
            else:
                shutdown_proxy_on_quit()
        finally:
            raise SystemExit(0)

    signal.signal(signal.SIGINT, _handle)
    sigterm = getattr(signal, "SIGTERM", None)
    if sigterm is not None:
        try:
            signal.signal(sigterm, _handle)
        except (OSError, ValueError):
            pass


def set_mode(mode: str) -> dict[str, Any]:
    normalized = str(mode).strip().lower()
    if normalized not in {"fallback", "always"}:
        raise ValueError("mode must be 'fallback' or 'always'")
    save_config({"mode": normalized})
    return proxy_status()


def set_server(target: str | None) -> dict[str, Any]:
    """Switch between the local LM Studio and a remote OpenAI-compatible server."""
    text = "" if target is None else str(target).strip()
    lowered = text.lower()
    if not text or lowered in {"local", "localhost", "127.0.0.1", "pc"}:
        save_config({
            "server_mode": "local",
            "lm_studio_url": addon.LOCAL_LM_STUDIO_URL,
        })
        return proxy_status()
    url = addon.normalize_server_url(text)
    if addon.is_local_server_url(url):
        save_config({
            "server_mode": "local",
            "lm_studio_url": addon.LOCAL_LM_STUDIO_URL,
        })
        return proxy_status()
    save_config({
        "server_mode": "remote",
        "remote_server_url": url,
        "lm_studio_url": url,
    })
    return proxy_status()


def format_status(status: dict[str, Any]) -> str:
    lm = status.get("lm_studio") or {}
    model = lm.get("model") or "no model loaded"
    display = lm.get("display_url") or addon.display_server_url(str(status.get("lm_studio_url") or ""))
    kind = "Local PC" if (status.get("server_mode") or "local") != "remote" else "Remote"
    lm_line = f"{kind} ({display}): " + ("reachable, " + model if lm.get("reachable") else "not reachable")
    return (
        f"Proxy: {'ON' if status.get('running') else 'OFF'}"
        f"  ({status.get('proxy')}"
        + (f", pid {status.get('pid')}" if status.get("pid") else "")
        + ")\n"
        f"Mode: {status.get('mode')}\n"
        f"AI server: {lm_line}\n"
        f"OFManager: {'running' if status.get('ofmanager_running') else 'not running'}"
    )


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Turn the OFManager Local AI proxy on or off.")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["on", "off", "status", "mode", "server", "gui"],
        help="on, off, status, mode, server, or gui (default: gui)",
    )
    parser.add_argument(
        "mode_value",
        nargs="?",
        help="For 'mode': fallback or always. For 'server': local or a URL such as 192.168.1.50:1234",
    )
    args = parser.parse_args(argv)
    command = args.command or "gui"
    if command == "gui":
        run_gui()
        return 0
    try:
        if command == "on":
            result = turn_on()
            print("Proxy ON. OFManager " + result["ofmanager"] + " with the local proxy.")
            print(format_status(result["status"]))
        elif command == "off":
            result = turn_off()
            print("Proxy OFF. OFManager " + result["ofmanager"] + " without the proxy.")
            print(format_status(result["status"]))
        elif command == "status":
            print(format_status(proxy_status()))
        elif command == "mode":
            if not args.mode_value:
                print(f"Current mode: {load_config().get('mode')}")
            else:
                status = set_mode(args.mode_value)
                print(f"Mode set to {status['mode']} (takes effect on the next AI reply).")
                print(format_status(status))
        elif command == "server":
            if not args.mode_value:
                status = proxy_status()
                print(format_status(status))
            else:
                status = set_server(args.mode_value)
                kind = "Local PC" if status.get("server_mode") != "remote" else "Remote"
                display = addon.display_server_url(str(status.get("lm_studio_url") or ""))
                print(f"AI server set to {kind} ({display}). Takes effect on the next AI reply — no OFManager restart needed.")
                print(format_status(status))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0



def bundled_asset(*relative: str) -> Path | None:
    """Locate a bundled file in script mode or a PyInstaller frozen build."""
    rel = Path(*relative)
    candidates = [
        BUNDLE_DIR / rel,
        BUNDLE_DIR / "assets" / rel.name,
        Path(__file__).resolve().parent / rel,
        Path(__file__).resolve().parent / "assets" / rel.name,
    ]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        meipass = Path(getattr(sys, "_MEIPASS", exe_dir))
        candidates.extend(
            [
                meipass / rel,
                meipass / "assets" / rel.name,
                exe_dir / rel,
                exe_dir / "assets" / rel.name,
            ]
        )
    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen:
            continue
        seen.add(resolved)
        if path.is_file():
            return path
    return None


def apply_window_icon(root: Any) -> None:
    """Set the window and taskbar icon in both script and frozen modes."""
    import tkinter as tk

    ico = bundled_asset("assets", "app.ico")
    png = bundled_asset("assets", "app.png")
    if ico is not None:
        ico_str = str(ico)
        try:
            root.iconbitmap(default=ico_str)
        except Exception:
            pass
        try:
            root.iconbitmap(ico_str)
        except Exception:
            pass
    if png is not None:
        try:
            photo = tk.PhotoImage(file=str(png))
            root.iconphoto(True, photo)
            root._app_icon_photo = photo  # noqa: SLF001 — keep a reference so Tk does not GC it
        except Exception:
            pass


def run_gui() -> None:
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title("OFManager Local AI")
    root.geometry("460x780")
    root.minsize(440, 700)
    root.configure(bg="#1f1f23")
    apply_window_icon(root)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("Body.TFrame", background="#1f1f23")
    style.configure("Card.TFrame", background="#2a2a30")
    style.configure("Title.TLabel", background="#1f1f23", foreground="#f4f4f5", font=("Segoe UI", 16, "bold"))
    style.configure("Sub.TLabel", background="#1f1f23", foreground="#a1a1aa", font=("Segoe UI", 9))
    style.configure("Card.TLabel", background="#2a2a30", foreground="#f4f4f5", font=("Segoe UI", 10))
    style.configure("Muted.TLabel", background="#2a2a30", foreground="#a1a1aa", font=("Segoe UI", 9))
    style.configure("Mode.TRadiobutton", background="#2a2a30", foreground="#f4f4f5", font=("Segoe UI", 10))
    style.map("Mode.TRadiobutton", background=[("active", "#2a2a30")], foreground=[("active", "#ffffff")])

    outer = ttk.Frame(root, style="Body.TFrame", padding=18)
    outer.pack(fill="both", expand=True)

    ttk.Label(outer, text="OFManager Local AI", style="Title.TLabel").pack(anchor="w")
    ttk.Label(
        outer,
        text="Routes OFManager's AI button through LM Studio. Only OFManager is proxied.",
        style="Sub.TLabel",
        wraplength=380,
    ).pack(anchor="w", pady=(4, 14))

    status_var = tk.StringVar(value="Checking…")
    lm_var = tk.StringVar(value="LM Studio: checking…")
    ofm_var = tk.StringVar(value="OFManager: checking…")
    initial = load_config()
    mode_var = tk.StringVar(value=initial.get("mode") or "fallback")
    server_mode_var = tk.StringVar(value=initial.get("server_mode") or "local")
    remote_var = tk.StringVar(
        value=addon.display_server_url(str(initial.get("remote_server_url") or ""))
    )
    server_note_var = tk.StringVar(value="")
    token_var = tk.StringVar(value=str(initial.get("api_key") or ""))
    cf_id_var = tk.StringVar(value=str(initial.get("cf_access_client_id") or ""))
    cf_secret_var = tk.StringVar(value=str(initial.get("cf_access_client_secret") or ""))
    busy = {"value": False}

    card = ttk.Frame(outer, style="Card.TFrame", padding=16)
    card.pack(fill="x")

    light = tk.Canvas(card, width=18, height=18, bg="#2a2a30", highlightthickness=0)
    light.grid(row=0, column=0, sticky="w")
    light.create_oval(2, 2, 16, 16, fill="#71717a", outline="")

    ttk.Label(card, textvariable=status_var, style="Card.TLabel").grid(row=0, column=1, sticky="w", padx=(8, 0))
    ttk.Label(card, textvariable=lm_var, style="Muted.TLabel").grid(row=1, column=0, columnspan=2, sticky="w", pady=(10, 0))
    ttk.Label(card, textvariable=ofm_var, style="Muted.TLabel").grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))

    button = tk.Button(
        outer,
        text="Turn ON",
        font=("Segoe UI", 14, "bold"),
        bg="#16a34a",
        fg="white",
        activebackground="#15803d",
        activeforeground="white",
        relief="flat",
        cursor="hand2",
        height=2,
    )
    button.pack(fill="x", pady=(16, 8))

    mode_card = ttk.Frame(outer, style="Card.TFrame", padding=16)
    mode_card.pack(fill="x", pady=(4, 8))
    ttk.Label(mode_card, text="When to use your AI server", style="Card.TLabel").pack(anchor="w")
    ttk.Radiobutton(
        mode_card,
        text="Fallback — only if OFManager's AI fails or refuses",
        value="fallback",
        variable=mode_var,
        style="Mode.TRadiobutton",
        command=lambda: apply_mode(),
    ).pack(anchor="w", pady=(8, 0))
    ttk.Radiobutton(
        mode_card,
        text="Always — every AI reply comes from your AI server",
        value="always",
        variable=mode_var,
        style="Mode.TRadiobutton",
        command=lambda: apply_mode(),
    ).pack(anchor="w", pady=(4, 0))

    server_card = ttk.Frame(outer, style="Card.TFrame", padding=16)
    server_card.pack(fill="x", pady=(0, 8))
    ttk.Label(server_card, text="AI Server", style="Card.TLabel").pack(anchor="w")
    ttk.Radiobutton(
        server_card,
        text="Local PC  (127.0.0.1:1234)",
        value="local",
        variable=server_mode_var,
        style="Mode.TRadiobutton",
        command=lambda: apply_server_mode(),
    ).pack(anchor="w", pady=(8, 0))
    ttk.Radiobutton(
        server_card,
        text="Remote Server",
        value="remote",
        variable=server_mode_var,
        style="Mode.TRadiobutton",
        command=lambda: apply_server_mode(),
    ).pack(anchor="w", pady=(4, 6))

    remote_row = ttk.Frame(server_card, style="Card.TFrame")
    remote_row.pack(fill="x")
    remote_entry = tk.Entry(
        remote_row,
        textvariable=remote_var,
        font=("Segoe UI", 10),
        bg="#1f1f23",
        fg="#f4f4f5",
        insertbackground="#f4f4f5",
        relief="flat",
        highlightthickness=1,
        highlightbackground="#3f3f46",
        highlightcolor="#60a5fa",
    )
    remote_entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))
    apply_btn = tk.Button(
        remote_row,
        text="Save",
        font=("Segoe UI", 9, "bold"),
        bg="#3f3f46",
        fg="white",
        activebackground="#52525b",
        activeforeground="white",
        relief="flat",
        cursor="hand2",
        padx=12,
        pady=4,
        command=lambda: apply_remote_url(),
    )
    apply_btn.pack(side="right")
    ttk.Label(
        server_card,
        text="Optional for HTTPS tunnels (Cloudflare Access or a Bearer token)",
        style="Muted.TLabel",
    ).pack(anchor="w", pady=(8, 2))

    def dark_entry(parent, variable, show=""):
        entry = tk.Entry(
            parent,
            textvariable=variable,
            show=show,
            font=("Segoe UI", 10),
            bg="#1f1f23",
            fg="#f4f4f5",
            insertbackground="#f4f4f5",
            relief="flat",
            highlightthickness=1,
            highlightbackground="#3f3f46",
            highlightcolor="#60a5fa",
        )
        entry.pack(fill="x", ipady=4, pady=(0, 4))
        return entry

    ttk.Label(server_card, text="Bearer token (optional)", style="Muted.TLabel").pack(anchor="w")
    token_entry = dark_entry(server_card, token_var, show="*")
    ttk.Label(server_card, text="Cloudflare Access Client ID (optional)", style="Muted.TLabel").pack(anchor="w")
    cf_id_entry = dark_entry(server_card, cf_id_var)
    ttk.Label(server_card, text="Cloudflare Access Client Secret (optional)", style="Muted.TLabel").pack(anchor="w")
    cf_secret_entry = dark_entry(server_card, cf_secret_var, show="*")
    ttk.Label(
        server_card,
        textvariable=server_note_var,
        style="Muted.TLabel",
        wraplength=360,
    ).pack(anchor="w", pady=(6, 0))

    hint = ttk.Label(
        outer,
        text="Switching Local or Remote takes effect on the next AI reply — no need to restart OFManager. Turning the proxy on or off does restart OFManager.",
        style="Sub.TLabel",
        wraplength=400,
    )
    hint.pack(anchor="w", pady=(4, 0))

    def set_light(color: str) -> None:
        light.delete("all")
        light.create_oval(2, 2, 16, 16, fill=color, outline="")

    def refresh() -> None:
        status = proxy_status()
        running = bool(status.get("running"))
        status_var.set(f"Proxy {'ON' if running else 'OFF'}  ·  {status.get('proxy')}")
        set_light("#22c55e" if running else "#71717a")
        lm = status.get("lm_studio") or {}
        display = lm.get("display_url") or addon.display_server_url(str(status.get("lm_studio_url") or ""))
        kind = "Local PC" if (status.get("server_mode") or "local") != "remote" else "Remote"
        if lm.get("reachable") and lm.get("model"):
            model = str(lm["model"])
            short = model if len(model) < 42 else "…" + model[-39:]
            lm_var.set(f"{kind} ({display}): reachable  ·  {short}")
        elif lm.get("reachable"):
            lm_var.set(f"{kind} ({display}): reachable, but no model is loaded")
        else:
            lm_var.set(f"{kind} ({display}): not reachable")
        ofm_var.set("OFManager: running" if status.get("ofmanager_running") else "OFManager: not running")
        current_mode = str(status.get("mode") or "fallback")
        if mode_var.get() != current_mode and not busy["value"]:
            mode_var.set(current_mode)
        current_server = str(status.get("server_mode") or "local")
        if server_mode_var.get() != current_server and not busy["value"]:
            server_mode_var.set(current_server)
        saved_remote = addon.display_server_url(str(status.get("remote_server_url") or ""))
        if not remote_entry.focus_get() is remote_entry and saved_remote and remote_var.get().strip() == "":
            remote_var.set(saved_remote)
        remote_enabled = server_mode_var.get() == "remote"
        state = "normal" if remote_enabled else "disabled"
        remote_entry.configure(state=state)
        apply_btn.configure(state=state)
        token_entry.configure(state=state)
        cf_id_entry.configure(state=state)
        cf_secret_entry.configure(state=state)
        button.configure(
            text="Turn OFF" if running else "Turn ON",
            bg="#dc2626" if running else "#16a34a",
            activebackground="#b91c1c" if running else "#15803d",
            state="disabled" if busy["value"] else "normal",
        )

    def apply_mode() -> None:
        try:
            set_mode(mode_var.get())
        except Exception as exc:
            messagebox.showerror("OFManager Local AI", str(exc))
        refresh()

    def apply_server_mode() -> None:
        if server_mode_var.get() == "local":
            try:
                set_server("local")
                server_note_var.set("Using this PC at 127.0.0.1:1234")
            except Exception as exc:
                messagebox.showerror("OFManager Local AI", str(exc))
            refresh()
            return
        address = remote_var.get().strip()
        if not address:
            saved = addon.display_server_url(str(load_config().get("remote_server_url") or ""))
            if saved:
                remote_var.set(saved)
                address = saved
        if not address:
            server_note_var.set("Enter a server address, then press Save.")
            refresh()
            return
        apply_remote_url()

    def apply_remote_url() -> None:
        address = remote_var.get().strip()
        if not address:
            server_note_var.set("Enter a server address, then press Save.")
            return
        try:
            url = addon.normalize_server_url(address)
            set_server(url)
            save_config({
                "api_key": token_var.get().strip(),
                "cf_access_client_id": cf_id_var.get().strip(),
                "cf_access_client_secret": cf_secret_var.get().strip(),
            })
            remote_var.set(addon.display_server_url(url))
            scheme = "https" if url.startswith("https://") else "http"
            server_note_var.set(
                f"Saved {addon.display_server_url(url)} ({scheme}). Takes effect on the next AI reply."
            )
        except Exception as exc:
            server_note_var.set(str(exc))
            messagebox.showerror("OFManager Local AI", str(exc))
            return
        refresh()

    def toggle() -> None:
        if busy["value"]:
            return
        busy["value"] = True
        button.configure(state="disabled")
        root.update_idletasks()
        try:
            running = bool(proxy_status().get("running"))
            if running:
                turn_off()
            else:
                lm = lm_studio_status()
                if not lm.get("reachable"):
                    display = lm.get("display_url") or addon.display_server_url(addon.lm_studio_base_url(load_config()))
                    proceed = messagebox.askyesno(
                        "AI server isn't reachable",
                        f"The selected AI server doesn't appear to be running at {display}.\n\n"
                        "Turn the proxy on anyway? AI replies will fail until that server is reachable and a model is loaded.",
                    )
                    if not proceed:
                        return
                turn_on()
        except Exception as exc:
            messagebox.showerror("OFManager Local AI", str(exc))
        finally:
            busy["value"] = False
            refresh()

    button.configure(command=toggle)
    remote_entry.bind("<Return>", lambda _event: apply_remote_url())
    remote_entry.bind("<FocusOut>", lambda _event: maybe_autosave_remote())

    def maybe_autosave_remote() -> None:
        if server_mode_var.get() != "remote" or busy["value"]:
            return
        address = remote_var.get().strip()
        if not address:
            return
        try:
            current = str(load_config().get("remote_server_url") or "")
            url = addon.normalize_server_url(address)
            if url != current:
                apply_remote_url()
        except ValueError:
            pass

    def tick() -> None:
        if not busy["value"]:
            refresh()
        root.after(2500, tick)

    closing = {"value": False}

    def on_close() -> None:
        if closing["value"]:
            return
        closing["value"] = True
        proxy_on = False
        try:
            proxy_on = bool(find_existing_mitmdump(load_config()))
        except Exception:
            proxy_on = False
        if proxy_on:
            try:
                status_var.set("Turning off proxy...")
                ofm_var.set("Relaunching OFManager without the proxy…")
                button.configure(state="disabled", text="Turning off…")
                root.update_idletasks()
            except Exception:
                pass
        try:
            shutdown_proxy_on_quit()
        except Exception as exc:
            addon.safe_log(f"quit cleanup failed: {type(exc).__name__}")
        try:
            root.destroy()
        except Exception:
            pass

    root.protocol("WM_DELETE_WINDOW", on_close)
    install_quit_cleanup_handlers(on_signal=on_close)

    refresh()
    root.after(2500, tick)
    root.mainloop()


if __name__ == "__main__":
    sys.exit(run_cli())
