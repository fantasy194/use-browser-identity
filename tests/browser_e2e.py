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


def decide_chrome_permission(page, decision: str, selector: str = "#approve", allow_without_prompt: bool = True) -> None:
    """Answer the native dialog belonging to this disposable Chromium window."""
    assert decision in ("Allow", "Deny")
    page.evaluate("document.title = 'Browser Identity E2E Permission'")
    page.locator(selector).click()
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
        if decision == "Allow" and allow_without_prompt and page.locator("#request").is_hidden():
            return  # Chrome can grant an already-consented permission without another dialog.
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

        other_host = f"http://localhost:{urlsplit(origin).port}"
        login = context.new_page()
        login.goto(other_host + "/")
        login.close()
        source.bring_to_front()
        before = list(FixtureHandler.requests)
        timed_out = client.call("browser_request", host=other_host, path="/api/check?expired=1", result="status")
        assert timed_out["state"] in ("unavailable", "expired") and timed_out.get("nextStep"), timed_out
        assert FixtureHandler.requests == before, "The unapproved host received a direct request"

        panel = context.new_page()
        panel.goto(f"chrome-extension://{EXTENSION_ID}/popup.html")
        panel.locator("#site-origin").fill(other_host)
        decide_chrome_permission(panel, "Allow", "#site-add", allow_without_prompt=False)
        panel.wait_for_function("() => chrome.permissions.contains({origins: ['http://localhost/*']})", timeout=10000)
        panel.close()
        source.bring_to_front()
        source.wait_for_timeout(9000)
        assert "/api/check?expired=1" not in FixtureHandler.requests, "An expired request was replayed after site authorization"
        later = client.call("browser_request", host=other_host, path="/api/check?new=1", result="status")
        assert later["state"] == "completed" and later["result"] == {"status": 200}, later
        assert client.call("browser_action_result", id=timed_out["id"])["state"] in ("unavailable", "expired")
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


def direct_request_checks(context, source, browser, client: MCPClient, origin: str) -> None:
    """A granted host permits direct GETs without consuming manual jobs."""
    shared_path = "/api/check?shared=manual"
    manual = client.call("request_browser_action", host=origin, action="check", path=shared_path)
    before = list(FixtureHandler.requests)
    pages_before = [page.url for page in context.pages]
    for path, mode, expected in (
        (shared_path, "status", {"status": 200}),
        ("/api/check?different=query", "status", {"status": 200}),
        ("/api/array?view=list", "count", {"status": 200, "count": 3}),
        ("/api/items?another=path", "count", {"status": 200, "count": 2}),
    ):
        result = client.call("browser_request", host=origin, path=path, result=mode)
        assert result["state"] == "completed" and result["result"] == expected, result
        assert not any(secret in json.dumps(result) for secret in ("fixture-auth", "fixture-body-never-returned"))
    url_path = "/api/check?key=%2F&key=hello+world"
    result = client.call("browser_request", url=origin + url_path + "#ignored", result="status")
    assert result["state"] == "completed" and result["result"] == {"status": 200}, result
    assert result["origin"] == origin and result["path"] == url_path, result
    source.wait_for_timeout(1000)
    assert FixtureHandler.requests[len(before):] == [
        shared_path, "/api/check?different=query", "/api/array?view=list", "/api/items?another=path", url_path
    ], "A manual request was dispatched or a direct request was duplicated"
    assert client.call("browser_action_result", id=manual["id"])["state"] == "pending"
    assert [page.url for page in context.pages] == pages_before
    assert not any(page.url.startswith(origin + "/") for page in context.pages)
    assert not any(
        item["type"] == "page" and item["url"].startswith(f"chrome-extension://{EXTENSION_ID}/popup.html")
        for item in browser.send("Target.getTargets")["targetInfos"]
    ), "A direct request opened the extension popup"
    popup = Popup(browser, source)
    shown = popup.wait_for_request()
    assert shown["origin"] == origin and shown["path"] == shared_path, shown
    popup.click("#reject")
    wait_result(client, source, manual["id"], "rejected")
    popup.close()

    panel = context.new_page()
    panel.goto(f"chrome-extension://{EXTENSION_ID}/popup.html")
    revoke = panel.get_by_role("button", name="撤销 http://127.0.0.1 的站点权限")
    revoke.wait_for(state="visible", timeout=10000)
    revoke.click()
    revoke.wait_for(state="detached", timeout=10000)
    assert panel.evaluate("() => chrome.permissions.contains({origins: ['http://127.0.0.1/*']})") is False
    panel.close()
    source.bring_to_front()
    before = list(FixtureHandler.requests)
    denied = client.call("browser_request", host=origin, path="/api/check?revoked=1", result="status")
    assert denied["state"] in ("unavailable", "expired") and denied.get("nextStep"), denied
    assert FixtureHandler.requests == before, "A request ran after Chrome host permission was revoked"
    print("PASS: direct multiple paths/query/result modes, manual queue isolation and host permission revocation")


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

    with temporary_workspace() as temporary:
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
                    worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker", timeout=10000)
                    assert worker.url.startswith(f"chrome-extension://{EXTENSION_ID}/"), worker.url
                    assert not any(item.url.startswith(origin + "/") for item in context.pages)
                    before_pages = [item.url for item in context.pages]
                    restarted = client.call("browser_request", host=origin, path="/api/check?first=approval", result="status")
                    assert restarted["state"] == "completed" and restarted["result"] == {"status": 200}, restarted
                    assert [item.url for item in context.pages] == before_pages
                    page.goto(origin + "/")
                    page.evaluate("""() => {
                      localStorage.setItem('fixture-local', 'local-secret');
                      sessionStorage.setItem('fixture-session', 'session-secret');
                    }""")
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
                        "cookieCount": 2, "httpOnlyCookieCount": 1, "localStorageCount": None,
                        "sessionStorageCount": None, "storageSource": "unavailable",
                    }, source=source)
                    assert FixtureHandler.requests == before_requests, "Inspect opened a page or made a network request"
                    assert [item.url for item in context.pages] == before_pages, "Inspect opened a tab"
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
                    print("PASS: first permission deny/allow, inactive/closed target, HttpOnly and path cookies, no-tab inspect, API requests without target tabs, options panel, navigation and queue rejection")
                    direct_request_checks(context, source, browser, client, origin)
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
