"""Exercise MCP, Native Messaging and the MV3 extension in an isolated browser.

Requires Windows, Python's Playwright package and its Chromium installation.
The test creates a temporary extension copy and Native Messaging registration.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import winreg
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "plugins" / "browser-identity" / "chrome"
MCP_SERVER = ROOT / "plugins" / "browser-identity" / "bridge" / "mcp_server.py"
EXTENSION_ID = "kkallcifnenhhilainncnomcnlgakdfk"
NATIVE_HOST = ROOT / "plugins" / "browser-identity" / "bridge" / "native_host.py"


@contextmanager
def isolated_native_host(base: Path):
    """Register a unique test host without touching the installed host."""
    name = "com.codex.browser_identity_e2e_" + uuid.uuid4().hex
    registry_path = "Software\\Google\\Chrome\\NativeMessagingHosts\\" + name
    extension = base / "extension"
    shutil.copytree(EXTENSION, extension)
    replacements = 0
    for script in extension.glob("*.js"):
        contents = script.read_text(encoding="utf-8")
        replacements += contents.count("com.codex.browser_identity")
        script.write_text(contents.replace("com.codex.browser_identity", name), encoding="utf-8")
    assert replacements, "The extension no longer refers to the native host"

    manifest_path = base / "native-host.json"
    launcher = base / "native-host.cmd"
    python = sys.executable.replace("%", "%%")
    bridge = str(NATIVE_HOST).replace("%", "%%")
    launcher.write_text(f'@echo off\r\nchcp 65001 >nul\r\n"{python}" "{bridge}"\r\n', encoding="utf-8")
    manifest_path.write_text(json.dumps({
        "name": name,
        "description": "Isolated browser identity test host",
        "path": str(launcher),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{EXTENSION_ID}/"],
    }), encoding="utf-8")
    views = (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY)
    registered = False
    try:
        for view in views:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, registry_path, 0, winreg.KEY_READ | view):
                    raise RuntimeError("Random test host name is already registered")
            except FileNotFoundError:
                pass
        for view in views:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, registry_path, 0, winreg.KEY_SET_VALUE | view) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(manifest_path))
                registered = True
        yield extension
    finally:
        if registered:
            for view in views:
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, registry_path, 0, winreg.KEY_READ | view) as key:
                        value = winreg.QueryValueEx(key, "")[0]
                        subkeys, values, _ = winreg.QueryInfoKey(key)
                    if value != str(manifest_path) or subkeys or values != 1:
                        raise RuntimeError("Test host registry key changed during the run")
                    winreg.DeleteKeyEx(winreg.HKEY_CURRENT_USER, registry_path, view, 0)
                except FileNotFoundError:
                    pass


@contextmanager
def temporary_workspace():
    directory = tempfile.TemporaryDirectory(prefix="browser-identity-e2e-")
    preserve = False
    try:
        yield directory.name
    except Exception as error:
        preserve = "SQLITE_CORRUPT_INDEX" in str(error)
        raise
    finally:
        if preserve:
            # Preserve only a reproducible synthetic database for integrity analysis.
            directory._finalizer.detach()
            print(f"Retained failed fixture database for analysis: {directory.name}", flush=True)
        else:
            # A disconnected native host can still be finishing its bounded poll.
            for attempt in range(60):
                try:
                    directory.cleanup()
                    break
                except PermissionError:
                    if attempt == 59:
                        raise
                    time.sleep(0.25)


class FixtureHandler(BaseHTTPRequestHandler):
    requests: list[str] = []

    def log_message(self, *_args: object) -> None:
        pass

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        self.requests.append(self.path)
        if path in ("/", "/next"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "session=fixture-auth; HttpOnly; Max-Age=3600; Path=/")
            self.send_header("Set-Cookie", "visible=fixture; Max-Age=3600; Path=/")
            self.send_header("Set-Cookie", "scoped=fixture-path; HttpOnly; Max-Age=3600; Path=/api")
            if self.headers.get("Host", "").split(":", 1)[0] == "sub.browser-identity.test":
                self.send_header("Set-Cookie", "parent=fixture-parent; Domain=browser-identity.test; HttpOnly; Max-Age=3600; Path=/")
            self.end_headers()
            self.wfile.write(b"<title>Browser Identity E2E</title><p>Fixture page</p>")
            return
        if path == "/api/redirect":
            self.send_response(302)
            self.send_header("Location", "/api/redirect-target")
            self.end_headers()
            return
        authenticated = "session=fixture-auth" in self.headers.get("Cookie", "")
        if not authenticated:
            self.send_response(401)
            self.end_headers()
            return
        body = {
            "/api/check": {"private": "fixture-body-never-returned"},
            "/api/array": [1, 2, 3],
            "/api/items": {"items": [1, 2]},
            "/api/redirect-target": {"unexpected": True},
        }.get(path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class MCPClient:
    def __init__(self, environment: dict[str, str]) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-u", str(MCP_SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=environment,
        )
        self.responses: queue.Queue[str] = queue.Queue()
        self.stderr_lines: list[str] = []
        self.counter = 0
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}})

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.responses.put(line)

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.stderr_lines.append(line.rstrip())

    def rpc(self, method: str, params: dict) -> dict:
        self.counter += 1
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.counter, "method": method, "params": params}) + "\n")
        self.process.stdin.flush()
        try:
            reply = json.loads(self.responses.get(timeout=25))
        except queue.Empty as exc:
            raise AssertionError("MCP server did not respond") from exc
        assert reply.get("id") == self.counter, reply
        if "error" in reply:
            diagnostics = None
            database = None
            try:
                database = sqlite3.connect(Path(os.environ["BROWSER_IDENTITY_DATA_DIR"]) / "queue.sqlite3", timeout=5)
                diagnostics = database.execute("PRAGMA integrity_check").fetchall()
            except sqlite3.Error as error:
                diagnostics = f"{type(error).__name__}: {error}"
            finally:
                if database:
                    database.close()
            raise AssertionError({
                "request": {"method": method, "params": params},
                "response": reply,
                "stderr": self.stderr_lines[-20:],
                "sqlite_integrity": diagnostics,
            })
        return reply["result"]

    def call(self, name: str, **arguments: object) -> dict:
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    def close(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def wait_result(client: MCPClient, page, job_id: str, expected_state: str) -> dict:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        result = client.call("browser_action_result", id=job_id)
        if result["state"] == expected_state:
            return result
        page.wait_for_timeout(100)
    raise AssertionError(f"Job did not reach {expected_state}: {result}")


def permanent_registration_snapshot() -> tuple:
    registry_path = r"Software\\Google\\Chrome\\NativeMessagingHosts\\com.codex.browser_identity"
    snapshot = []
    for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, registry_path, 0, winreg.KEY_READ | view) as key:
                snapshot.append(winreg.QueryValueEx(key, ""))
        except FileNotFoundError:
            snapshot.append(None)
    return tuple(snapshot)


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("This check requires Windows Native Messaging registration.")
    fixture = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    threading.Thread(target=fixture.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{fixture.server_port}"
    previous_data_dir = os.environ.get("BROWSER_IDENTITY_DATA_DIR")
    registration_before = permanent_registration_snapshot()
    try:
        with temporary_workspace() as temporary, ExitStack() as stack:
            base = Path(temporary)
            extension = stack.enter_context(isolated_native_host(base))
            environment = os.environ.copy()
            environment["BROWSER_IDENTITY_DATA_DIR"] = str(base / "data")
            os.environ["BROWSER_IDENTITY_DATA_DIR"] = environment["BROWSER_IDENTITY_DATA_DIR"]
            client = MCPClient(environment)
            try:
                with sync_playwright() as playwright:
                    args = [f"--disable-extensions-except={extension}", f"--load-extension={extension}"]
                    context = playwright.chromium.launch_persistent_context(
                        str(base / "profile"), channel="chromium", headless=True, args=args,
                    )
                    try:
                        source = context.pages[0]
                        source.goto(origin + "/")
                        source.evaluate("""() => {
                          localStorage.setItem('fixture-local', 'local-secret');
                          sessionStorage.setItem('fixture-session', 'session-secret');
                        }""")
                        worker = context.service_workers[0] if context.service_workers else context.wait_for_event(
                            "serviceworker", timeout=10000,
                        )
                        assert worker.url.startswith(f"chrome-extension://{EXTENSION_ID}/")

                        def perform(action: str, path: str = "/", expected: dict | None = None) -> dict:
                            job = client.call("request_browser_action", host=origin, action=action, path=path)
                            result = wait_result(client, source, job["id"], "completed")
                            sanitized = json.dumps(result, ensure_ascii=False)
                            assert not any(secret in sanitized for secret in (
                                "fixture-auth", "fixture-path", "local-secret", "session-secret",
                            )), result
                            if expected is not None:
                                assert result["result"] == expected, result
                            return result

                        perform("inspect", expected={
                            "cookieCount": 2, "httpOnlyCookieCount": 1, "localStorageCount": 1,
                            "sessionStorageCount": 1, "storageSource": "existing_tab",
                        })
                        source.goto("about:blank")
                        pages_before = [page.url for page in context.pages]
                        before_requests = list(FixtureHandler.requests)
                        perform("cookies", "/api/check", {"cookieCount": 3, "httpOnlyCookieCount": 2})
                        perform("inspect", expected={
                            "cookieCount": 2, "httpOnlyCookieCount": 1, "localStorageCount": None,
                            "sessionStorageCount": None, "storageSource": "unavailable",
                        })
                        assert FixtureHandler.requests == before_requests, "Inspect made a network request"
                        assert [page.url for page in context.pages] == pages_before, "Inspect opened a tab"

                        perform("check", "/api/check", {"status": 200})
                        perform("count", "/api/array", {"status": 200, "count": 3})
                        perform("count", "/api/items", {"status": 200, "count": 2})
                        assert [page.url for page in context.pages] == pages_before, "A background request opened a tab"
                        browser = context.browser.new_browser_cdp_session()
                        assert not any(
                            target["type"] == "page" and target["url"].startswith(
                                f"chrome-extension://{EXTENSION_ID}/popup.html"
                            ) for target in browser.send("Target.getTargets")["targetInfos"]
                        ), "A request opened the extension panel"

                        perform("open", "/next", {"opened": True})
                        opened = next((page for page in context.pages if page.url.startswith(origin + "/next")), None)
                        assert opened is not None, "Explicit open did not create a target page"
                        assert opened.evaluate("location.origin") == origin
                        assert source.url == "about:blank"
                    finally:
                        context.close()

                    context = playwright.chromium.launch_persistent_context(
                        str(base / "profile"), channel="chromium", headless=True, args=args,
                    )
                    try:
                        page = context.pages[0]
                        pages_before = [item.url for item in context.pages]
                        result = client.call("browser_request", url=origin + "/api/check?after=restart")
                        assert result["state"] == "completed" and result["result"] == {"status": 200}, result
                        assert [item.url for item in context.pages] == pages_before
                    finally:
                        context.close()
                print("PASS: automatic cookies, inspect, check, count, explicit open, no target tab, browser restart")
            finally:
                client.close()
    finally:
        if previous_data_dir is None:
            os.environ.pop("BROWSER_IDENTITY_DATA_DIR", None)
        else:
            os.environ["BROWSER_IDENTITY_DATA_DIR"] = previous_data_dir
        assert permanent_registration_snapshot() == registration_before, "Installed native-host registration changed"
        fixture.shutdown()
        fixture.server_close()


if __name__ == "__main__":
    main()
