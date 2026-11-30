"""Regression tests for the local queue and its two process protocols."""

import concurrent.futures
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import queue_store
import mcp_server


HERE = Path(__file__).resolve().parent


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.previous_directory = os.environ.get("BROWSER_IDENTITY_DATA_DIR")
        os.environ["BROWSER_IDENTITY_DATA_DIR"] = self.directory.name

    def tearDown(self):
        if self.previous_directory is None:
            os.environ.pop("BROWSER_IDENTITY_DATA_DIR", None)
        else:
            os.environ["BROWSER_IDENTITY_DATA_DIR"] = self.previous_directory
        self.directory.cleanup()

    def test_origins_and_paths(self):
        self.assertEqual(queue_store.normalize_origin("Example.COM:443"), "https://example.com")
        self.assertEqual(queue_store.normalize_origin("http://127.0.0.1:8080/"), "http://127.0.0.1:8080")
        self.assertEqual(queue_store.normalize_origin("https://[::1]:443"), "https://[::1]")
        self.assertEqual(queue_store.normalize_origin("https://例子.测试"), "https://xn--fsqu00a.xn--0zwm56d")
        self.assertEqual(queue_store.normalize_origin("https://xn--fsqu00a.测试"), "https://xn--fsqu00a.xn--0zwm56d")
        for invalid in ("https://user@example.com", "http://example.com", "http://127.1", "https://example.com/x", "https://example.com\\@evil.com", "https://faß.de"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                queue_store.normalize_origin(invalid)
        for invalid in ("//evil.com", "/\\evil.com", "https://evil.com", "/path#fragment", "/path\r\nother"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                queue_store.validate_path(invalid)
        self.assertEqual(queue_store.validate_path("/api/items?q=hello"), "/api/items?q=hello")
        route = "/app/#/orders?state=open"
        self.assertEqual(queue_store.request("portal.example", "open", route)["path"], route)
        with self.assertRaises(ValueError):
            queue_store.request("portal.example", "check", route)

    def test_origin_specific_peek_and_reject_after_claim(self):
        first = queue_store.request("first.example", "inspect")
        second = queue_store.request("second.example", "inspect")
        self.assertEqual(queue_store.peek()["id"], first["id"])
        self.assertEqual(queue_store.peek("https://SECOND.example:443")["id"], second["id"])
        self.assertIsNone(queue_store.peek("https://third.example"))
        self.assertEqual(queue_store.claim(second["id"])["id"], second["id"])
        self.assertFalse(queue_store.reject(second["id"]))
        self.assertEqual(queue_store.result(second["id"])["state"], "claimed")
        self.assertTrue(queue_store.reject(first["id"]))
        self.assertEqual(queue_store.result(first["id"])["state"], "rejected")

    def test_claim_is_single_consumer_and_expiry_is_enforced(self):
        request = queue_store.request("example.com", "inspect")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            claims = list(executor.map(lambda _: queue_store.claim(request["id"]), range(8)))
        self.assertEqual(sum(item is not None for item in claims), 1)
        connection = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        with connection:
            connection.execute("UPDATE jobs SET expires = 0 WHERE id = ?", (request["id"],))
        connection.close()
        self.assertFalse(queue_store.finish(request["id"], {"error": "failed"}))
        # Records older than the retention period are removed.
        self.assertEqual(queue_store.result(request["id"])["state"], "not_found")

    def test_rejects_extra_result_data_and_retains_valid_result(self):
        request = queue_store.request("example.com", "inspect")
        queue_store.claim(request["id"])
        with self.assertRaises(ValueError):
            queue_store.finish(request["id"], {"cookieVisible": True, "localStorageCount": 1, "sessionStorageCount": 0, "cookie": "secret"})
        self.assertEqual(queue_store.result(request["id"])["state"], "claimed")
        value = {"cookieVisible": True, "localStorageCount": 1, "sessionStorageCount": None}
        self.assertTrue(queue_store.finish(request["id"], value))
        self.assertEqual(queue_store.result(request["id"])["result"], value)
        self.assertFalse(queue_store.finish(request["id"], value))

    def test_last_second_approval_has_time_to_return_a_receipt(self):
        job = queue_store.request("portal.example", "check")
        database = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        try:
            now = time.time()
            with database:
                database.execute("UPDATE jobs SET expires = ? WHERE id = ?", (now + 1, job["id"]))
            self.assertIsNotNone(queue_store.claim(job["id"]))
            deadline, = database.execute("SELECT expires FROM jobs WHERE id = ?", (job["id"],)).fetchone()
            self.assertGreaterEqual(deadline, now + queue_store.EXECUTION_GRACE_SECONDS)
            with database:
                database.execute("UPDATE jobs SET expires = ? WHERE id = ?", (now - 1, job["id"]))
            self.assertEqual(queue_store.result(job["id"])["state"], "expired")
        finally:
            database.close()

    def test_count_requires_success_status_and_nonnegative_integer(self):
        request = queue_store.request("example.com", "count", "/api/items")
        queue_store.claim(request["id"])
        for value in ({"status": 401, "count": 1}, {"status": 200, "count": -1}, {"status": 200, "count": True}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                queue_store.finish(request["id"], value)
        self.assertTrue(queue_store.finish(request["id"], {"status": 200, "count": 3}))

    def test_result_wait_observes_browser_decision(self):
        from threading import Timer

        job = queue_store.request("portal.example", "inspect")
        decision = Timer(0.1, queue_store.reject, args=(job["id"],))
        decision.start()
        try:
            result = mcp_server._call_tool({
                "name": "browser_action_result",
                "arguments": {"id": job["id"], "wait_seconds": 2},
            })
            self.assertEqual(json.loads(result["content"][0]["text"])["state"], "rejected")
        finally:
            decision.join()

    def test_stdio_and_native_messaging_round_trip(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "request_browser_action", "arguments": {"host": "example.com", "action": "check", "path": "/api"}}},
        ]
        process = subprocess.run(
            [sys.executable, "-B", str(HERE / "mcp_server.py")],
            input="\n".join(json.dumps(message) for message in messages) + "\n",
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
        replies = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        request = json.loads(replies[1]["result"]["content"][0]["text"])

        operations = [
            {"op": "peek", "origin": "https://example.com"},
            {"op": "claim", "id": request["id"]},
            {"op": "finish", "id": request["id"], "result": {"status": 204}},
        ]
        frames = []
        for operation in operations:
            encoded = json.dumps(operation).encode("utf-8")
            frames.append(struct.pack("<I", len(encoded)) + encoded)
        native = subprocess.run(
            [sys.executable, "-B", str(HERE / "native_host.py")],
            input=b"".join(frames),
            capture_output=True,
            check=True,
        )
        output = native.stdout
        responses = []
        while output:
            length = struct.unpack("<I", output[:4])[0]
            responses.append(json.loads(output[4:4 + length]))
            output = output[4 + length:]
        self.assertEqual(responses[0]["job"]["id"], request["id"])
        self.assertEqual(responses[1]["job"]["path"], "/api")
        self.assertEqual(responses[2], {"ok": True})
        self.assertEqual(queue_store.result(request["id"])["result"], {"status": 204})


if __name__ == "__main__":
    unittest.main()
