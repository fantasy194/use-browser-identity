"""Exercise MCP, Native Messaging and the MV3 extension in an isolated browser.

Requires Windows, Python's Playwright package and its Chromium installation.
The test creates a temporary extension copy and Native Messaging registration.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import shutil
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
from urllib.error import HTTPError
from urllib.request import urlopen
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
          disabled: document.querySelector('#approve')?.disabled,
          approveText: document.querySelector('#approve')?.textContent
        }))()"""
        while time.monotonic() < deadline:
            current = self.evaluate(expression)
            if current and current["visible"] and current["status"] != "正在检查请求…":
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


def decide_chrome_permission(page, decision: str) -> None:
    """Answer the native dialog belonging to this disposable Chromium window."""
    assert decision in ("Allow", "Deny")
    page.evaluate("document.title = 'Browser Identity E2E Permission'")
    page.locator("#approve").click()
    script = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
$root = [System.Windows.Automation.AutomationElement]::RootElement
$condition = New-Object System.Windows.Automation.PropertyCondition(
  [System.Windows.Automation.AutomationElement]::NameProperty,
  'Browser Identity E2E Permission - Google Chrome for Testing')
$window = $root.FindFirst([System.Windows.Automation.TreeScope]::Children, $condition)
if (!$window) { exit 2 }
$elements = $window.FindAll([System.Windows.Automation.TreeScope]::Descendants,
  [System.Windows.Automation.Condition]::TrueCondition)
foreach ($element in $elements) {
  if ($element.Current.ControlType -eq [System.Windows.Automation.ControlType]::Window -and
      $element.Current.Name -like '*requested additional permissions*') {
    $buttonCondition = New-Object System.Windows.Automation.PropertyCondition(
      [System.Windows.Automation.AutomationElement]::NameProperty, 'DECISION')
    $button = $element.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $buttonCondition)
    if (!$button) { exit 2 }
    $button.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
    exit 0
  }
}
exit 2
""".replace("DECISION", decision)
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        result = subprocess.run(["powershell", "-NoProfile", "-EncodedCommand", encoded], capture_output=True)
        if result.returncode == 0:
            return
        page.wait_for_timeout(200)
    raise AssertionError(f"The Chromium permission dialog did not offer {decision}")


def first_permission_checks(playwright, profile: Path, extension: Path, client: MCPClient, origin: str, other_origin: str) -> None:
    context = playwright.chromium.launch_persistent_context(
        str(profile), channel="chromium", headless=False,
        args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}",
              "--enable-unsafe-extension-debugging", "--force-renderer-accessibility", "--lang=en-US"],
    )
    try:
        target = context.pages[0]
        target.goto(origin + "/")
        target.evaluate("""() => {
          localStorage.setItem('fixture-local', 'local-secret');
          sessionStorage.setItem('fixture-session', 'session-secret');
        }""")
        source = context.new_page()
        source.goto(other_origin + "/")
        source.bring_to_front()
        fixture_cookies = context.cookies(origin)
        assert len(fixture_cookies) == 2 and sum(c["httpOnly"] for c in fixture_cookies) == 1, [
            {"name": cookie["name"], "domain": cookie["domain"], "path": cookie["path"], "httpOnly": cookie["httpOnly"]}
            for cookie in fixture_cookies
        ]
        worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker", timeout=10000)
        assert worker.url.startswith(f"chrome-extension://{EXTENSION_ID}/"), worker.url
        browser = context.browser.new_browser_cdp_session()

        for decision in ("Deny", "Allow"):
            job = client.call("request_browser_action", host=origin, action="inspect")
            popup = Popup(browser, source)
            shown = popup.wait_for_request()
            assert shown["origin"] == origin and not shown["disabled"], shown
            assert shown["approveText"] == "继续授权", shown
            with context.expect_page() as info:
                popup.click("#approve")
            approval = info.value
            approval.wait_for_url(f"chrome-extension://{EXTENSION_ID}/approval.html*", timeout=10000)
            approval.locator("#request").wait_for(state="visible", timeout=10000)
            assert approval.locator("#origin").inner_text() == origin
            decide_chrome_permission(approval, decision)
            result = wait_result(client, source, job["id"], "rejected" if decision == "Deny" else "completed")
            if decision == "Allow":
                assert result["result"] == {
                    "cookieCount": 2, "httpOnlyCookieCount": 1,
                    "localStorageCount": 1, "sessionStorageCount": 1,
                    "storageSource": "existing_tab",
                }, result
            approval.close()
            popup.close()
            source.bring_to_front()
    finally:
        context.close()


def permanent_registration_snapshot() -> tuple:
    registry_path = r"Software\Google\Chrome\NativeMessagingHosts\com.codex.browser_identity"
    snapshot = []
    for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, registry_path, 0, winreg.KEY_READ | view) as key:
                snapshot.append(winreg.QueryValueEx(key, ""))
        except FileNotFoundError:
            snapshot.append(None)
    return tuple(snapshot)


def parent_domain_scope_checks(playwright, base: Path, extension: Path, client: MCPClient, port: int) -> None:
    """Show Chrome's cookie filtering with child-only and explicit parent grants."""
    origin = f"http://sub.browser-identity.test:{port}"
    for grant_parent in (False, True):
        test_extension = base / ("parent-grant-extension" if grant_parent else "child-grant-extension")
        shutil.copytree(extension, test_extension)
        manifest_path = test_extension / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["permissions"].append("cookies")
        manifest["optional_permissions"].remove("cookies")
        manifest["host_permissions"] = ["http://sub.browser-identity.test/*"]
        if grant_parent:
            manifest["host_permissions"].append("http://browser-identity.test/*")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        context = playwright.chromium.launch_persistent_context(
            str(base / ("parent-grant-profile" if grant_parent else "child-grant-profile")),
            channel="chromium", headless=True,
            args=[f"--disable-extensions-except={test_extension}", f"--load-extension={test_extension}",
                  "--enable-unsafe-extension-debugging", "--host-resolver-rules=MAP sub.browser-identity.test 127.0.0.1",
                  "--no-proxy-server"],
        )
        try:
            page = context.pages[0]
            page.goto(origin + "/")
            all_cookies = context.cookies(origin)
            assert len(all_cookies) == 3 and sum(cookie["httpOnly"] for cookie in all_cookies) == 2
            job = client.call("request_browser_action", host=origin, action="cookies")
            popup = Popup(context.browser.new_browser_cdp_session(), page)
            shown = popup.wait_for_request()
            assert shown["origin"] == origin and shown["approveText"] == "允许并执行", shown
            popup.click("#approve")
            result = wait_result(client, page, job["id"], "completed")
            expected = {"cookieCount": 3, "httpOnlyCookieCount": 2} if grant_parent else {
                "cookieCount": 2, "httpOnlyCookieCount": 1
            }
            assert result["result"] == expected, result
            assert "fixture-parent" not in json.dumps(result)
            popup.close()
        finally:
            context.close()
    print("PASS: child-only grant omits the parent-domain cookie; a separate parent grant includes it")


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
        environment = os.environ.copy()
        environment["BROWSER_IDENTITY_DATA_DIR"] = str(base / "data")
        previous_data_dir = os.environ.get("BROWSER_IDENTITY_DATA_DIR")
        registration_before = permanent_registration_snapshot()
        stack = ExitStack()
        client = None
        try:
            extension = stack.enter_context(isolated_native_host(base))
            client = MCPClient(environment)
            os.environ["BROWSER_IDENTITY_DATA_DIR"] = environment["BROWSER_IDENTITY_DATA_DIR"]
            with sync_playwright() as playwright:
                first_permission_checks(playwright, base / "profile", extension, client, origin, other_origin)
                context = playwright.chromium.launch_persistent_context(
                    str(base / "profile"), channel="chromium", headless=True,
                    args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}", "--enable-unsafe-extension-debugging"],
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

                    def perform(action: str, path: str = "/", expected: dict | None = None, source=None) -> dict:
                        source = source or page
                        job = client.call("request_browser_action", host=origin, action=action, path=path)
                        popup = Popup(browser, source)
                        shown = popup.wait_for_request()
                        assert shown["origin"] == origin and not shown["disabled"], shown
                        if action not in ("inspect", "cookies") or path != "/":
                            assert shown["path"] == path, shown
                        popup.click("#approve")
                        result = wait_result(client, source, job["id"], "completed")
                        popup.close()
                        sanitized = json.dumps(result, ensure_ascii=False)
                        assert not any(secret in sanitized for secret in (
                            "fixture-auth", "fixture-path", "fixture-body-never-returned", "local-secret", "session-secret"
                        )), result
                        if expected is not None:
                            assert result["result"] == expected, result
                        return result

                    perform("inspect", expected={
                        "cookieCount": 2, "httpOnlyCookieCount": 1, "localStorageCount": 1,
                        "sessionStorageCount": 1, "storageSource": "existing_tab",
                    })
                    perform("check", "/api/check", {"status": 200})
                    perform("count", "/api/array", {"status": 200, "count": 3})
                    perform("count", "/api/items", {"status": 200, "count": 2})
                    perform("check", "/api/redirect", {"error": "failed"})
                    assert "/api/redirect-target" not in FixtureHandler.requests
                    perform("open", "/next", {"opened": True})
                    page.wait_for_url(origin + "/next", timeout=10000)
                    assert page.evaluate("sessionStorage.getItem('fixture-session')") == "session-secret"

                    source = context.new_page()
                    source.goto(other_origin + "/")
                    source.bring_to_front()
                    perform("inspect", expected={
                        "cookieCount": 2, "httpOnlyCookieCount": 1, "localStorageCount": 1,
                        "sessionStorageCount": 1, "storageSource": "existing_tab",
                    }, source=source)
                    page.close()
                    before_requests = list(FixtureHandler.requests)
                    before_pages = [item.url for item in context.pages]
                    perform("cookies", "/api/check", {"cookieCount": 3, "httpOnlyCookieCount": 2}, source=source)
                    assert FixtureHandler.requests == before_requests, "Cookie-only query made a network request"
                    assert [item.url for item in context.pages] == before_pages, "Cookie-only query opened a tab"
                    perform("inspect", expected={
                        "cookieCount": 2, "httpOnlyCookieCount": 1, "localStorageCount": 1,
                        "sessionStorageCount": None, "storageSource": "temporary_tab",
                    }, source=source)
                    assert not any(item.url.startswith(origin + "/") for item in context.pages)

                    before_pages = [item.url for item in context.pages]
                    perform("check", "/api/check", {"status": 200}, source=source)
                    perform("count", "/api/array", {"status": 200, "count": 3}, source=source)
                    perform("count", "/api/items", {"status": 200, "count": 2}, source=source)
                    assert [item.url for item in context.pages] == before_pages, "An API request opened a target tab"

                    job = client.call("request_browser_action", host=origin, action="check", path="/api/check")
                    with context.expect_page() as info:
                        worker.evaluate("() => chrome.runtime.openOptionsPage()")
                    panel = info.value
                    panel.wait_for_url(f"chrome-extension://{EXTENSION_ID}/popup.html*", timeout=10000)
                    panel.locator("#request").wait_for(state="visible", timeout=10000)
                    assert panel.locator("#origin").inner_text() == origin
                    panel.locator("#approve").click()
                    assert wait_result(client, source, job["id"], "completed")["result"] == {"status": 200}
                    panel.close()
                    source.bring_to_front()
                    assert not any(item.url.startswith(origin + "/") for item in context.pages)

                    perform("open", "/next", {"opened": True}, source=source)
                    opened = next((item for item in context.pages if item.url.startswith(origin + "/next")), None)
                    assert opened is not None, "An unrelated source tab did not open a new target tab"
                    assert source.url == other_origin + "/"
                    opened.close()
                    source.bring_to_front()

                    job = client.call("request_browser_action", host=origin, action="check", path="/api/check")
                    popup = Popup(browser, source)
                    shown = popup.wait_for_request()
                    assert shown["origin"] == origin and not shown["disabled"], shown
                    assert client.call("browser_action_result", id=job["id"])["state"] == "pending"
                    popup.click("#reject")
                    wait_result(client, source, job["id"], "rejected")
                    popup.close()

                    first = client.call("request_browser_action", host=origin, action="check", path="/api/check")
                    second = client.call("request_browser_action", host=other_origin, action="count", path="/api/items")
                    popup = Popup(browser, source)
                    shown = popup.wait_for_request()
                    assert shown["origin"] == origin and shown["path"] == "/api/check", shown
                    popup.click("#reject")
                    wait_result(client, source, first["id"], "rejected")
                    popup.close()
                    popup = Popup(browser, source)
                    shown = popup.wait_for_request()
                    assert shown["origin"] == other_origin and shown["path"] == "/api/items", shown
                    popup.click("#reject")
                    wait_result(client, source, second["id"], "rejected")
                    popup.close()
                    print("PASS: first permission deny/allow, inactive/closed target, HttpOnly and path cookies, temporary storage, API requests without target tabs, options panel, navigation and queue rejection")
                finally:
                    context.close()
                parent_domain_scope_checks(playwright, base, extension, client, fixture.server_port)
        finally:
            if client:
                client.close()
            if previous_data_dir is None:
                os.environ.pop("BROWSER_IDENTITY_DATA_DIR", None)
            else:
                os.environ["BROWSER_IDENTITY_DATA_DIR"] = previous_data_dir
            stack.close()
            assert permanent_registration_snapshot() == registration_before, "Installed native-host registration changed"
            fixture.shutdown()
            other.shutdown()


if __name__ == "__main__":
    main()
