"""Exercise REST requests through an isolated Chrome and local test server.

Run from the repository root with: python -u tests/rest_browser_e2e.py
The test uses its own browser profile and a unique Native Messaging host.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from browser_e2e import (
    EXTENSION_ID,
    FixtureHandler,
    MCPClient,
    isolated_native_host,
    permanent_registration_snapshot,
    temporary_workspace,
)


class RestFixture(FixtureHandler):
    received: list[dict] = []
    slow_started = threading.Event()

    def handle_rest(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else None
        authenticated = "session=fixture-auth" in self.headers.get("Cookie", "")
        self.received.append({
            "method": self.command,
            "path": self.path,
            "authenticated": authenticated,
            "body": body,
            "body_present": bool(raw),
            "content_type": self.headers.get("Content-Type"),
        })
        if isinstance(body, dict) and body.get("delay"):
            self.slow_started.set()
            time.sleep(body["delay"])
        if isinstance(body, dict) and body.get("dropConnection"):
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            self.close_connection = True
            return
        status = 401 if not authenticated else 403 if isinstance(body, dict) and body.get("forceStatus") == 403 else 200
        response_data = {"value": 1} if isinstance(body, dict) and body.get("noArray") else {"items": [1, 2]}
        response = json.dumps(response_data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(response)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self) -> None:
        if urlsplit(self.path).path == "/api/rest":
            self.handle_rest()
        else:
            super().do_GET()

    do_HEAD = handle_rest
    do_POST = handle_rest
    do_PUT = handle_rest
    do_PATCH = handle_rest
    do_DELETE = handle_rest
    do_OPTIONS = handle_rest


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("This check needs Windows Native Messaging registration.")
    fixture = ThreadingHTTPServer(("127.0.0.1", 0), RestFixture)
    threading.Thread(target=fixture.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{fixture.server_port}"
    path = "/api/rest?kind=review&item=%2F&item=hello+world"
    url = origin + path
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
                    context = playwright.chromium.launch_persistent_context(
                        str(base / "profile"), channel="chromium", headless=True,
                        args=[f"--disable-extensions-except={extension}", f"--load-extension={extension}"],
                    )
                    try:
                        source = context.pages[0]
                        source.goto(origin + "/")
                        assert any(cookie["httpOnly"] for cookie in context.cookies(origin))
                        source.goto("about:blank")
                        worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker", timeout=10000)
                        assert worker.url.startswith(f"chrome-extension://{EXTENSION_ID}/")
                        pages_before = [page.url for page in context.pages]
                        browser = context.browser.new_browser_cdp_session()
                        popup_url = f"chrome-extension://{EXTENSION_ID}/popup.html"

                        def request(method: str, *, target: str = url, body_present: bool = False,
                                    body=None, result: str = "status") -> dict:
                            arguments = {"url": target, "method": method, "result": result}
                            if body_present:
                                arguments["body"] = body
                            return client.call("browser_request", **arguments)

                        bodies = {
                            "GET": (False, None),
                            "HEAD": (False, None),
                            "POST": (True, {"subject": "你好", "count": 2}),
                            "PUT": (True, ["one", 2]),
                            "PATCH": (True, {"active": True}),
                            "DELETE": (True, None),
                            "OPTIONS": (False, None),
                        }
                        for method, (body_present, body) in bodies.items():
                            before = len(RestFixture.received)
                            result = request(method, target=url + "#ignored", body_present=body_present, body=body)
                            assert result["state"] == "completed" and result["result"] == {"status": 200}, result
                            assert len(RestFixture.received) == before + 1
                            event = RestFixture.received[-1]
                            assert event["method"] == method and event["path"] == path and event["authenticated"], event
                            assert event["body_present"] == body_present and event["body"] == body, event
                            if body_present:
                                assert event["content_type"].startswith("application/json"), event
                            assert [page.url for page in context.pages] == pages_before
                            assert not any(
                                target["type"] == "page" and target["url"].startswith(popup_url)
                                for target in browser.send("Target.getTargets")["targetInfos"]
                            ), "The request opened the extension approval page"

                        # JSON primitive values and the legacy host/path form are preserved.
                        for body in (False, 1.25, "hello"):
                            before = len(RestFixture.received)
                            result = client.call("browser_request", host=origin, path="/api/rest?other=1",
                                                 method="POST", body=body, result="count")
                            assert result["state"] == "completed" and result["result"] == {"status": 200, "count": 2}, result
                            assert len(RestFixture.received) == before + 1
                            assert RestFixture.received[-1]["body"] == body

                        before = len(RestFixture.received)
                        denied = request("POST", body_present=True, body={"forceStatus": 403})
                        assert denied["state"] == "completed" and denied["result"] == {"status": 403}, denied
                        assert len(RestFixture.received) == before + 1
                        for body, expected_status in (({"forceStatus": 403}, 403), ({"noArray": True}, 200)):
                            before = len(RestFixture.received)
                            result = request("POST", body_present=True, body=body, result="count")
                            assert result["state"] == "completed" and result["result"] == {
                                "status": expected_status, "error": "count_unavailable",
                            }, result
                            assert len(RestFixture.received) == before + 1

                        # A slow request must not prevent another request from being claimed.
                        slow_client = MCPClient(environment)
                        second_slow_client = MCPClient(environment)
                        fast_client = MCPClient(environment)
                        try:
                            before = len(RestFixture.received)
                            RestFixture.slow_started.clear()
                            with ThreadPoolExecutor(max_workers=3) as executor:
                                slow = executor.submit(
                                    slow_client.call, "browser_request", url=url + "&case=slow1",
                                    method="POST", body={"delay": 5},
                                )
                                second_slow = executor.submit(
                                    second_slow_client.call, "browser_request", url=url + "&case=slow2",
                                    method="POST", body={"delay": 5},
                                )
                                assert RestFixture.slow_started.wait(timeout=10), "Slow request was not received"
                                deadline = time.monotonic() + 10
                                while len(RestFixture.received) < before + 2 and time.monotonic() < deadline:
                                    time.sleep(0.05)
                                assert len(RestFixture.received) >= before + 2, "Second slow request was not received"
                                started = time.monotonic()
                                fast = executor.submit(
                                    fast_client.call, "browser_request", url=url + "&case=fast",
                                    method="POST", body={"fast": True},
                                )
                                fast_result = fast.result(timeout=10)
                                assert fast_result["state"] == "completed" and fast_result["result"] == {"status": 200}, fast_result
                                assert time.monotonic() - started < 4 and not slow.done() and not second_slow.done(), "Slow requests blocked the fast request"
                                for pending in (slow, second_slow):
                                    slow_result = pending.result(timeout=10)
                                    assert slow_result["state"] == "completed" and slow_result["result"] == {"status": 200}, slow_result
                            events = RestFixture.received[before:]
                            assert len(events) == 3, events
                            for case in ("slow1", "slow2", "fast"):
                                assert sum(event["path"].endswith(f"&case={case}") for event in events) == 1
                        finally:
                            slow_client.close()
                            second_slow_client.close()
                            fast_client.close()

                        # A lost response may already have changed server state. It must not be replayed.
                        before = len(RestFixture.received)
                        result = request("POST", body_present=True, body={"dropConnection": True})
                        assert result["state"] == "completed" and result["result"] == {"error": "outcome_unknown"}, result
                        source.wait_for_timeout(500)
                        assert len(RestFixture.received) == before + 1
                        assert [page.url for page in context.pages] == pages_before
                        print("PASS: all REST methods, JSON values, HttpOnly session, concurrent requests, no tabs or approvals, no replay")
                    finally:
                        context.close()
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
