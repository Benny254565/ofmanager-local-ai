"""Server selection, config persistence, and offline-server responsiveness."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import addon
import toggle_proxy


def _closed_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class ServerSelectionTests(unittest.TestCase):
    def test_remote_without_url_stays_selectable(self) -> None:
        calls: list[str] = []
        plan = toggle_proxy.commit_server_choice(
            "remote",
            "  ",
            "",
            saver=lambda target: calls.append(target),
        )
        self.assertEqual(calls, [])
        self.assertEqual(plan["ui_mode"], "remote")
        self.assertTrue(plan["fields_enabled"])
        self.assertTrue(plan["pending_remote"])
        self.assertIsNone(plan["persist"])
        self.assertIn("Enter a server address", plan["note"])
        # The old bug copied server_mode "local" back onto the radio and
        # disabled the address box, so Remote looked like a dead placeholder.
        self.assertEqual(
            toggle_proxy.next_server_mode_from_refresh(
                plan["ui_mode"],
                "local",
                pending_remote=plan["pending_remote"],
                fields_focused=False,
            ),
            "remote",
        )

    def test_invalid_remote_url_keeps_fields_enabled(self) -> None:
        plan = toggle_proxy.plan_server_choice("remote", "ftp://files.example/model", "")
        self.assertEqual(plan["ui_mode"], "remote")
        self.assertTrue(plan["fields_enabled"])
        self.assertTrue(plan["pending_remote"])
        self.assertIsNone(plan["persist"])
        self.assertTrue(plan["error"])

    def test_lan_and_https_tunnel_plans(self) -> None:
        lan = toggle_proxy.plan_server_choice("remote", "192.168.1.50:1234", "")
        self.assertEqual(lan["persist"], "remote")
        self.assertEqual(lan["url"], "http://192.168.1.50:1234/v1")
        self.assertTrue(lan["fields_enabled"])
        tunnel = toggle_proxy.plan_server_choice(
            "remote",
            "https://anvil-llm.example.trycloudflare.com",
            "",
        )
        self.assertEqual(tunnel["persist"], "remote")
        self.assertEqual(tunnel["url"], "https://anvil-llm.example.trycloudflare.com/v1")
        self.assertIn("https", tunnel["note"])

    def test_saved_remote_url_is_reused_when_the_box_is_empty(self) -> None:
        plan = toggle_proxy.plan_server_choice("remote", "", "https://anvil-llm.example.com/v1")
        self.assertEqual(plan["persist"], "remote")
        self.assertEqual(plan["url"], "https://anvil-llm.example.com/v1")
        self.assertFalse(plan["pending_remote"])

    def test_local_choice_disables_remote_fields(self) -> None:
        calls: list[str] = []
        plan = toggle_proxy.commit_server_choice(
            "local",
            "https://anvil-llm.example.com",
            "https://anvil-llm.example.com/v1",
            saver=lambda target: calls.append(target),
        )
        self.assertEqual(calls, ["local"])
        self.assertEqual(plan["ui_mode"], "local")
        self.assertFalse(plan["fields_enabled"])
        self.assertFalse(plan["pending_remote"])

    def test_refresh_follows_saved_mode_when_not_editing(self) -> None:
        self.assertEqual(
            toggle_proxy.next_server_mode_from_refresh(
                "local",
                "remote",
                pending_remote=False,
                fields_focused=False,
            ),
            "remote",
        )
        self.assertEqual(
            toggle_proxy.next_server_mode_from_refresh(
                "remote",
                "local",
                pending_remote=False,
                fields_focused=True,
            ),
            "remote",
        )

    def test_set_server_persists_without_probing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "mode": "always",
                        "server_mode": "local",
                        "remote_server_url": "",
                        "system_prompt": "keep me",
                        "api_key": "secret",
                        "proxy_port": 8899,
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(toggle_proxy, "CONFIG_PATH", path), patch.object(
                toggle_proxy, "lm_studio_status"
            ) as probe, patch.object(addon, "http_json") as http:
                started = time.perf_counter()
                saved = toggle_proxy.set_server("https://anvil-llm.example.com")
                lan = toggle_proxy.set_server("192.168.1.40:1234")
                local = toggle_proxy.set_server("local")
                elapsed = time.perf_counter() - started
            probe.assert_not_called()
            http.assert_not_called()
            self.assertLess(elapsed, 1.0)
            self.assertEqual(saved["server_mode"], "remote")
            self.assertEqual(saved["remote_server_url"], "https://anvil-llm.example.com/v1")
            self.assertEqual(saved["system_prompt"], "keep me")
            self.assertEqual(saved["api_key"], "secret")
            self.assertEqual(lan["remote_server_url"], "http://192.168.1.40:1234/v1")
            self.assertEqual(local["server_mode"], "local")
            self.assertEqual(local["lm_studio_url"], addon.LOCAL_LM_STUDIO_URL)
            reloaded = addon.load_config(path)
            self.assertEqual(reloaded["server_mode"], "local")
            self.assertEqual(reloaded["mode"], "always")
            self.assertEqual(reloaded["system_prompt"], "keep me")
            self.assertEqual(reloaded["api_key"], "secret")
            self.assertEqual(reloaded["proxy_port"], 8899)
            self.assertEqual(reloaded["lm_studio_url"], addon.LOCAL_LM_STUDIO_URL)
            # The LAN address is remembered so Remote can be selected again.
            self.assertEqual(reloaded["remote_server_url"], "http://192.168.1.40:1234/v1")
            with patch.object(toggle_proxy, "CONFIG_PATH", path):
                plan = toggle_proxy.commit_server_choice("remote", "", reloaded["remote_server_url"])
            self.assertEqual(plan["persist"], "remote")
            self.assertEqual(plan["url"], "http://192.168.1.40:1234/v1")
            disk = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(disk["server_mode"], "remote")
            self.assertEqual(disk["remote_server_url"], "http://192.168.1.40:1234/v1")
            self.assertEqual(disk["system_prompt"], "keep me")


class OfflineServerTests(unittest.TestCase):
    def test_closed_port_probe_is_fast_and_skips_http(self) -> None:
        port = _closed_port()
        with patch.object(addon, "http_json") as http:
            started = time.perf_counter()
            status = toggle_proxy.lm_studio_status(
                {
                    "server_mode": "remote",
                    "remote_server_url": f"http://127.0.0.1:{port}/v1",
                }
            )
            elapsed = time.perf_counter() - started
        http.assert_not_called()
        self.assertFalse(status["reachable"])
        self.assertEqual(status["error"], "offline")
        self.assertLess(elapsed, 1.5)

    def test_remote_probe_uses_short_timeout_and_skips_native_api(self) -> None:
        seen: dict[str, object] = {}

        def fake_tcp(host: str, port: int, timeout: float) -> bool:
            seen["host"] = host
            seen["port"] = port
            seen["timeout"] = timeout
            return False

        with patch.object(addon, "tcp_reachable", fake_tcp), patch.object(addon, "http_json") as http:
            status = toggle_proxy.lm_studio_status(
                {
                    "server_mode": "remote",
                    "remote_server_url": "https://anvil-llm.example.com/v1",
                }
            )
        http.assert_not_called()
        self.assertFalse(status["reachable"])
        self.assertEqual(seen["host"], "anvil-llm.example.com")
        self.assertEqual(seen["port"], 443)
        self.assertEqual(seen["timeout"], addon.REMOTE_HEALTH_CONNECT_TIMEOUT)
        self.assertLessEqual(float(seen["timeout"]), 2.0)

    def test_http_json_offline_fails_fast(self) -> None:
        port = _closed_port()
        started = time.perf_counter()
        with self.assertRaises(TimeoutError) as caught:
            addon.http_json(f"http://127.0.0.1:{port}/v1/models", timeout=30)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2.5)
        self.assertIn("not reachable", str(caught.exception).lower())

    def test_http_json_bypasses_a_dead_proxy_env(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = b'{"data":[{"id":"m"}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(
                os.environ,
                {
                    "http_proxy": "http://127.0.0.1:9",
                    "https_proxy": "http://127.0.0.1:9",
                    "HTTP_PROXY": "http://127.0.0.1:9",
                    "HTTPS_PROXY": "http://127.0.0.1:9",
                    "no_proxy": "",
                    "NO_PROXY": "",
                },
                clear=False,
            ):
                started = time.perf_counter()
                payload = addon.http_json(f"http://127.0.0.1:{port}/models", timeout=5)
                elapsed = time.perf_counter() - started
            self.assertEqual(payload["data"][0]["id"], "m")
            self.assertLess(elapsed, 2.0)
        finally:
            server.shutdown()
            server.server_close()

    def test_resolve_model_does_not_probe_twice_when_offline(self) -> None:
        calls = {"n": 0}

        def fake(url, payload=None, timeout=30, headers=None, config=None):
            calls["n"] += 1
            raise TimeoutError("AI server is not reachable at 127.0.0.1:9")

        original = addon.http_json
        addon.http_json = fake
        try:
            with self.assertRaises(RuntimeError) as caught:
                addon.resolve_model({"model": "auto", "lm_studio_url": "http://127.0.0.1:9/v1"})
        finally:
            addon.http_json = original
        self.assertEqual(calls["n"], 1)
        self.assertIn("not reachable", str(caught.exception).lower())

    def test_call_lm_studio_does_not_retry_when_offline(self) -> None:
        calls = {"n": 0}

        def fake(url, payload=None, timeout=30, headers=None, config=None):
            calls["n"] += 1
            raise TimeoutError("AI server is not reachable at 127.0.0.1:9")

        original = addon.http_json
        addon.http_json = fake
        try:
            with self.assertRaises(RuntimeError):
                addon.call_lm_studio(
                    {"model": "gemma", "lm_studio_url": "http://127.0.0.1:9/v1", "timeout_seconds": 90},
                    [{"role": "user", "content": "hi"}],
                )
        finally:
            addon.http_json = original
        self.assertEqual(calls["n"], 1)

    def test_call_lm_studio_still_retries_a_slow_generation(self) -> None:
        calls = {"n": 0}

        def fake(url, payload=None, timeout=30, headers=None, config=None):
            calls["n"] += 1
            raise urllib.error.URLError(TimeoutError("timed out"))

        original = addon.http_json
        addon.http_json = fake
        try:
            with self.assertRaises(RuntimeError):
                addon.call_lm_studio(
                    {"model": "gemma", "lm_studio_url": "http://127.0.0.1:1234/v1"},
                    [{"role": "user", "content": "hi"}],
                )
        finally:
            addon.http_json = original
        self.assertEqual(calls["n"], 2)

    def test_compose_failure_copy_distinguishes_remote(self) -> None:
        text, why = addon.compose_failure_copy(
            {"server_mode": "remote"},
            TimeoutError("AI server is not reachable at anvil.example:443"),
        )
        self.assertIn("remote AI server", text)
        self.assertEqual(why, "Remote AI server unavailable")
        local_text, local_why = addon.compose_failure_copy(
            {"server_mode": "local"},
            TimeoutError("AI server is not reachable at 127.0.0.1:1234"),
        )
        self.assertIn("LM Studio", local_text)
        self.assertEqual(local_why, "Local LM Studio unavailable")


class UiSmokeTests(unittest.TestCase):
    def test_modules_import_and_gui_entrypoint_exists(self) -> None:
        self.assertTrue(callable(toggle_proxy.run_gui))
        self.assertTrue(callable(toggle_proxy.plan_server_choice))
        self.assertTrue(callable(addon.tcp_reachable))

    def test_remote_radio_enables_entry_and_accepts_text(self) -> None:
        try:
            import tkinter as tk
            from tkinter import ttk
        except Exception as exc:  # pragma: no cover - environment without Tk
            self.skipTest(f"tkinter unavailable: {exc}")
        try:
            root = tk.Tk()
        except tk.TclError as exc:  # pragma: no cover - no display
            self.skipTest(f"no display: {exc}")
        root.withdraw()
        try:
            style = ttk.Style(root)
            try:
                style.theme_use("clam")
            except tk.TclError:
                pass
            style.configure(
                "Mode.TRadiobutton",
                background="#2a2a30",
                foreground="#f4f4f5",
                font=("Segoe UI", 10),
            )
            style.map(
                "Mode.TRadiobutton",
                background=[("active", "#2a2a30"), ("selected", "#2a2a30")],
                foreground=[("disabled", "#71717a"), ("selected", "#ffffff"), ("active", "#ffffff")],
            )
            mode = tk.StringVar(value="local")
            remote = tk.StringVar()
            note = tk.StringVar()
            pending = {"value": False}
            entry = tk.Entry(
                root,
                textvariable=remote,
                state="disabled",
                bg="#1f1f23",
                fg="#f4f4f5",
                disabledbackground="#232328",
                disabledforeground="#71717a",
            )
            entry.pack()

            def on_choose() -> None:
                plan = toggle_proxy.plan_server_choice(mode.get(), remote.get(), "")
                pending["value"] = bool(plan["pending_remote"])
                mode.set(plan["ui_mode"])
                entry.configure(state="normal" if plan["fields_enabled"] else "disabled")
                note.set(str(plan["note"]))

            local = ttk.Radiobutton(
                root,
                text="Local PC  (127.0.0.1:1234)",
                value="local",
                variable=mode,
                command=on_choose,
                style="Mode.TRadiobutton",
            )
            remote_radio = ttk.Radiobutton(
                root,
                text="Remote Server",
                value="remote",
                variable=mode,
                command=on_choose,
                style="Mode.TRadiobutton",
            )
            local.pack()
            remote_radio.pack()
            root.update_idletasks()
            self.assertEqual(str(entry.cget("state")), "disabled")
            remote_radio.invoke()
            root.update_idletasks()
            self.assertEqual(mode.get(), "remote")
            self.assertEqual(str(entry.cget("state")), "normal")
            self.assertTrue(pending["value"])
            self.assertIn("Enter a server address", note.get())
            entry.focus_set()
            entry.insert(0, "https://anvil-llm.example.com")
            root.update()
            self.assertEqual(remote.get(), "https://anvil-llm.example.com")
            # A status refresh that still sees server_mode=local must not snap back.
            mode.set(
                toggle_proxy.next_server_mode_from_refresh(
                    mode.get(),
                    "local",
                    pending_remote=pending["value"],
                    fields_focused=False,
                )
            )
            self.assertEqual(mode.get(), "remote")
            self.assertEqual(str(entry.cget("state")), "normal")
            typed = toggle_proxy.plan_server_choice("remote", remote.get(), "")
            self.assertEqual(typed["persist"], "remote")
            self.assertEqual(typed["url"], "https://anvil-llm.example.com/v1")
            root.update_idletasks()
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
