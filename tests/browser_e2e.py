"""Exercise MCP, Native Messaging and the MV3 extension in an isolated browser.

Requires Windows, Python's Playwright package and its Chromium installation.
No existing Chrome profile or production site is used. The installer refuses to
replace an existing Native Messaging registration.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "plugins" / "browser-identity" / "chrome"
MCP_SERVER = ROOT / "plugins" / "browser-identity" / "bridge" / "mcp_server.py"
EXTENSION_ID = "kkallcifnenhhilainncnomcnlgakdfk"


class FixtureHandler(BaseHTTPRequestHandler):
    requests: list[str] = []

    def log_message(self, *_args: object) -> None:
        pass

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        self.requests.append(path)
        if path in ("/", "/next"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "session=fixture-auth; HttpOnly; Path=/")
            self.send_header("Set-Cookie", "visible=fixture; Path=/")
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
        self.counter = 0
        threading.Thread(target=self._read, daemon=True).start()
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}})

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.responses.put(line)

    def rpc(self, method: str, params: dict) -> dict:
        self.counter += 1
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.counter, "method": method, "params": params}) + "\n")
        self.process.stdin.flush()
        try:
            reply = json.loads(self.responses.get(timeout=10))
        except queue.Empty as exc:
            raise AssertionError("MCP server did not respond") from exc
        assert reply.get("id") == self.counter, reply
        assert "error" not in reply, reply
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


class Popup:
    def __init__(self, browser_session, page) -> None:
        self.browser = browser_session
        self.page = page
        self.events: queue.Queue[dict] = queue.Queue()
        self.counter = 0
        self.browser.on("Target.receivedMessageFromTarget", self.events.put)
        popup_url = f"chrome-extension://{EXTENSION_ID}/popup.html"
        existing = self.browser.send("Target.getTargets")["targetInfos"]
        for item in existing:
            if item["type"] == "page" and item["url"] == popup_url:
                self.browser.send("Target.closeTarget", {"targetId": item["targetId"]})
        page.wait_for_timeout(200)
        tabs = [
            tab for tab in self.browser.send("Target.getTargets", {"filter": [{"type": "tab"}]})["targetInfos"]
            if tab["url"] == page.url
        ]
        assert len(tabs) == 1, tabs
        self.browser.send("Extensions.triggerAction", {"id": EXTENSION_ID, "targetId": tabs[0]["targetId"]})
        deadline = time.monotonic() + 10
        target = None
        while time.monotonic() < deadline:
            targets = self.browser.send("Target.getTargets")["targetInfos"]
            target = next((item for item in targets if item["type"] == "page" and item["url"] == popup_url), None)
            if target:
                break
            page.wait_for_timeout(100)
        assert target, "Extension popup did not open"
        self.target_id = target["targetId"]
        self.session_id = self.browser.send("Target.attachToTarget", {"targetId": self.target_id, "flatten": False})["sessionId"]

    def evaluate(self, expression: str):
        self.counter += 1
        self.browser.send("Target.sendMessageToTarget", {
            "sessionId": self.session_id,
            "message": json.dumps({"id": self.counter, "method": "Runtime.evaluate", "params": {"expression": expression, "returnByValue": True}}),
        })
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.page.wait_for_timeout(50)
            while not self.events.empty():
                event = self.events.get_nowait()
                if event.get("sessionId") != self.session_id:
                    continue
                response = json.loads(event["message"])
                if response.get("id") != self.counter:
                    continue
                assert "error" not in response, response
                result = response["result"]
                assert "exceptionDetails" not in result, result
                return result["result"].get("value")
        raise AssertionError("Popup evaluation timed out")

    def wait_for_request(self) -> dict:
        deadline = time.monotonic() + 10
        expression = """(() => ({
          status: document.querySelector('#status')?.textContent,
          visible: !!document.querySelector('#request') && !document.querySelector('#request').hidden,
          origin: document.querySelector('#origin')?.textContent,
          action: document.querySelector('#action')?.textContent,
          path: document.querySelector('#path')?.textContent,
          disabled: document.querySelector('#approve')?.disabled
        }))()"""
        while time.monotonic() < deadline:
            current = self.evaluate(expression)
            if current and current["visible"]:
                return current
            self.page.wait_for_timeout(100)
        raise AssertionError(f"Popup did not display a request: {current}")

    def click(self, selector: str) -> None:
        self.evaluate(f"document.querySelector({json.dumps(selector)}).click(); true")

    def close(self) -> None:
        try:
            self.browser.send("Target.closeTarget", {"targetId": self.target_id})
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                targets = self.browser.send("Target.getTargets")["targetInfos"]
                if not any(item["targetId"] == self.target_id for item in targets):
                    break
                self.page.wait_for_timeout(50)
        except Exception:
            pass  # Navigating the inspected tab can already close its popup.
        self.browser.remove_listener("Target.receivedMessageFromTarget", self.events.put)


def wait_result(client: MCPClient, page, job_id: str, expected_state: str) -> dict:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        result = client.call("browser_action_result", id=job_id)
        if result["state"] == expected_state:
            return result
        page.wait_for_timeout(100)
    raise AssertionError(f"Job did not reach {expected_state}: {result}")


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("This end-to-end check requires Windows Native Messaging registration.")
    fixture = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    other = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    for server in (fixture, other):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{fixture.server_port}"
    other_origin = f"http://127.0.0.1:{other.server_port}"
    try:
        urlopen(origin + "/api/check", timeout=5)
        raise AssertionError("The fixture should require its session cookie")
    except HTTPError as error:
        assert error.code == 401, error.code

    with tempfile.TemporaryDirectory(prefix="browser-identity-e2e-") as temporary:
        base = Path(temporary)
        install_dir = base / "native host"
        environment = os.environ.copy()
        environment["BROWSER_IDENTITY_DATA_DIR"] = str(base / "data")
        previous_data_dir = os.environ.get("BROWSER_IDENTITY_DATA_DIR")
        installed = False
        client = None
        try:
            install = ["powershell", "-NoProfile", "-File", str(ROOT / "scripts" / "install-native-host.ps1"), "-InstallDir", str(install_dir), "-PythonPath", sys.executable]
            subprocess.run(install, check=True, capture_output=True, text=True)
            installed = True
            subprocess.run(install, check=True, capture_output=True, text=True)
            client = MCPClient(environment)
            os.environ["BROWSER_IDENTITY_DATA_DIR"] = environment["BROWSER_IDENTITY_DATA_DIR"]
            with sync_playwright() as playwright:
                context = playwright.chromium.launch_persistent_context(
                    str(base / "profile"), channel="chromium", headless=True,
                    args=[f"--disable-extensions-except={EXTENSION}", f"--load-extension={EXTENSION}", "--enable-unsafe-extension-debugging"],
                )
                try:
                    page = context.pages[0]
                    page.goto(origin + "/")
                    page.evaluate("""() => {
                      localStorage.setItem('fixture-local', 'local-secret');
                      sessionStorage.setItem('fixture-session', 'session-secret');
                    }""")
                    worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker", timeout=10000)
                    assert worker.url.startswith(f"chrome-extension://{EXTENSION_ID}/"), worker.url
                    browser = context.browser.new_browser_cdp_session()

                    def perform(action: str, path: str = "/", expected: dict | None = None) -> dict:
                        job = client.call("request_browser_action", host=origin, action=action, path=path)
                        popup = Popup(browser, page)
                        shown = popup.wait_for_request()
                        assert shown["origin"] == origin and not shown["disabled"], shown
                        if action != "inspect":
                            assert shown["path"] == path, shown
                        popup.click("#approve")
                        result = wait_result(client, page, job["id"], "completed")
                        popup.close()
                        sanitized = json.dumps(result, ensure_ascii=False)
                        assert not any(secret in sanitized for secret in (
                            "fixture-auth", "fixture-body-never-returned", "local-secret", "session-secret"
                        )), result
                        if expected is not None:
                            assert result["result"] == expected, result
                        return result

                    perform("inspect", expected={"cookieVisible": True, "localStorageCount": 1, "sessionStorageCount": 1})
                    perform("check", "/api/check", {"status": 200})
                    perform("count", "/api/array", {"status": 200, "count": 3})
                    perform("count", "/api/items", {"status": 200, "count": 2})
                    perform("check", "/api/redirect", {"error": "failed"})
                    assert "/api/redirect-target" not in FixtureHandler.requests
                    perform("open", "/next", {"opened": True})
                    page.wait_for_url(origin + "/next", timeout=10000)
                    assert page.evaluate("sessionStorage.getItem('fixture-session')") == "session-secret"

                    job = client.call("request_browser_action", host=origin, action="check", path="/api/check")
                    page.goto(other_origin + "/")
                    popup = Popup(browser, page)
                    shown = popup.wait_for_request()
                    assert shown["origin"] == origin and shown["disabled"], shown
                    assert client.call("browser_action_result", id=job["id"])["state"] == "pending"
                    popup.click("#reject")
                    wait_result(client, page, job["id"], "rejected")
                    popup.close()

                    first = client.call("request_browser_action", host=origin, action="check", path="/api/check")
                    second = client.call("request_browser_action", host=other_origin, action="count", path="/api/items")
                    popup = Popup(browser, page)
                    shown = popup.wait_for_request()
                    assert shown["origin"] == other_origin and shown["path"] == "/api/items", shown
                    popup.click("#reject")
                    wait_result(client, page, second["id"], "rejected")
                    popup.close()
                    page.goto(origin + "/")
                    popup = Popup(browser, page)
                    shown = popup.wait_for_request()
                    assert shown["origin"] == origin and shown["path"] == "/api/check", shown
                    popup.click("#reject")
                    wait_result(client, page, first["id"], "rejected")
                    popup.close()
                    print("PASS: 401 baseline, session inspection, authenticated GET, both count formats, redirect refusal, same-tab navigation, host mismatch/rejection and origin selection")
                finally:
                    context.close()
        finally:
            if client:
                client.close()
            if previous_data_dir is None:
                os.environ.pop("BROWSER_IDENTITY_DATA_DIR", None)
            else:
                os.environ["BROWSER_IDENTITY_DATA_DIR"] = previous_data_dir
            if installed:
                subprocess.run(["powershell", "-NoProfile", "-File", str(ROOT / "scripts" / "uninstall-native-host.ps1"), "-InstallDir", str(install_dir)], check=True, capture_output=True, text=True)
            fixture.shutdown()
            other.shutdown()


if __name__ == "__main__":
    main()
