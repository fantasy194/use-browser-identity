"""Regression tests for the local queue and its two process protocols."""

import concurrent.futures
import contextlib
import io
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import queue_store
import mcp_server
import native_host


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
        self.assertEqual(queue_store.request("portal.example", "inspect")["path"], "/")
        self.assertEqual(queue_store.request("portal.example", "inspect", "/account/settings")["path"], "/account/settings")
        for invalid in ("//evil.example/", "/\\evil.example/", "https://evil.example/"):
            with self.subTest(inspect_path=invalid), self.assertRaises(ValueError):
                queue_store.request("portal.example", "inspect", invalid)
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

    def test_site_watch_matches_exact_host_all_ports_and_ignores_manual_and_expired(self):
        old = queue_store.request("example.com:8443", "check", "/api?x=1")
        wrong_host = queue_store.request("example.com.evil", "check", "/api", delivery="direct")
        subdomain = queue_store.request("sub.example.com", "check", "/api", delivery="direct")
        wrong_action = queue_store.request("example.com:8443", "inspect", "/api?x=1")
        expired = queue_store.request("example.com:8443", "check", "/api?x=1", delivery="direct")
        matching_check = queue_store.request("example.com:8443", "check", "/api?x=1", delivery="direct")
        matching_count = queue_store.request("example.com", "count", "/other?x=2", delivery="direct")
        database = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        try:
            with database:
                for created, job in enumerate((old, wrong_host, subdomain, wrong_action, expired, matching_check, matching_count), 1):
                    database.execute("UPDATE jobs SET created = ? WHERE id = ?", (created, job["id"]))
                database.execute("UPDATE jobs SET expires = ? WHERE id = ?", (time.time() - 1, expired["id"]))
        finally:
            database.close()
        sites = [{"scheme": "https", "hostname": "example.com"}]
        self.assertEqual(queue_store.watch_sites(sites, timeout=0)["id"], matching_check["id"])
        self.assertEqual(queue_store.peek()["id"], old["id"])
        self.assertIsNotNone(queue_store.claim(matching_check["id"]))
        self.assertEqual(queue_store.watch_sites(sites, timeout=0)["id"], matching_count["id"])
        self.assertIsNotNone(queue_store.claim(matching_count["id"]))
        self.assertIsNone(queue_store.watch_sites(sites, timeout=0))
        self.assertEqual(queue_store.result(old["id"])["state"], "pending")

    def test_watch_sites_validates_grants_and_ipv6(self):
        job = queue_store.request("https://[::1]:8443", "check", "/api", delivery="direct")
        self.assertEqual(queue_store.watch_sites([{"scheme": "https", "hostname": "[::1]"}], timeout=0)["id"], job["id"])
        for invalid in (
            {"scheme": "https"},
            {"scheme": "ftp", "hostname": "example.com"},
            {"scheme": "https", "hostname": "*.example.com"},
            {"scheme": "https", "hostname": "example.com:8443"},
            {"scheme": "https", "hostname": "EXAMPLE.com"},
            {"scheme": "https", "hostname": "example.com", "extra": "secret"},
        ):
            with self.subTest(site=invalid):
                self.assertEqual(native_host.handle({"op": "watch_sites", "sites": [invalid]}), {"ok": False, "error": "invalid_message"})
        with self.assertRaises(ValueError):
            queue_store.request("example.com", "inspect", delivery="direct")

    def test_watch_accepts_many_grants_and_nonloopback_http_grants(self):
        job = queue_store.request("example.com:8443", "check", "/api", delivery="direct")
        sites = [{"scheme": "https", "hostname": f"site{index}.example"} for index in range(200)]
        sites.extend([
            {"scheme": "http", "hostname": "intranet.example"},
            {"scheme": "https", "hostname": "example.com"},
        ])
        self.assertEqual(queue_store.watch_sites(sites, timeout=0)["id"], job["id"])

    def test_watch_polls_without_mutating_the_queue(self):
        queue_store.request("example.com", "inspect")
        statements = []
        original_connection = queue_store._connection

        def tracked_connection():
            connection = original_connection()
            connection.set_trace_callback(statements.append)
            return connection

        site = {"scheme": "https", "hostname": "example.com"}
        with patch.object(queue_store, "_connection", side_effect=tracked_connection):
            self.assertIsNone(queue_store.watch_sites([site], timeout=0.02))
        self.assertTrue(any(statement.lstrip().upper().startswith("SELECT") for statement in statements))
        self.assertFalse(any(statement.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE")) for statement in statements))

    def test_watch_adds_pending_index_to_existing_queue(self):
        database = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        try:
            with database:
                database.execute(
                    "CREATE TABLE jobs (id TEXT PRIMARY KEY, origin TEXT NOT NULL, action TEXT NOT NULL, "
                    "path TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, result TEXT)"
                )
                database.execute(
                    "CREATE INDEX jobs_pending_watch ON jobs(origin, path, action, created, id) WHERE state = 'pending'"
                )
                database.execute(
                    "INSERT INTO jobs VALUES (?, ?, ?, ?, 'pending', ?, ?, NULL)",
                    ("a" * 32, "https://example.com", "check", "/api", time.time(), time.time() + 60),
                )
            site = {"scheme": "https", "hostname": "example.com"}
            self.assertIsNone(queue_store.watch_sites([site], timeout=0))
            self.assertEqual(queue_store.peek()["id"], "a" * 32)
            direct = queue_store.request("example.com", "check", "/api", delivery="direct")
            self.assertEqual(queue_store.watch_sites([site], timeout=0)["id"], direct["id"])
            indexes = database.execute("PRAGMA index_list(jobs)").fetchall()
            self.assertTrue(any(row[1] == "jobs_delivery_state_created" and row[4] == 0 for row in indexes))
            self.assertFalse(any(row[1] in ("jobs_pending_watch", "jobs_direct_sites") for row in indexes))
            self.assertEqual(database.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            plan = database.execute(
                "EXPLAIN QUERY PLAN SELECT id, origin, action, path, site FROM jobs INDEXED BY jobs_delivery_state_created "
                "WHERE state = 'pending' AND delivery = 'direct' AND expires > ? AND action IN ('check', 'count') "
                "ORDER BY created, id",
                (0,),
            ).fetchall()
            self.assertTrue(any("jobs_delivery_state_created" in row[3] for row in plan))
        finally:
            database.close()

    def test_migration_retires_old_partial_indexes_and_preserves_jobs(self):
        database = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        try:
            with database:
                database.execute(
                    "CREATE TABLE jobs (id TEXT PRIMARY KEY, origin TEXT NOT NULL, action TEXT NOT NULL, "
                    "path TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, result TEXT, "
                    "delivery TEXT NOT NULL DEFAULT 'manual', site TEXT)"
                )
                database.execute("CREATE INDEX jobs_pending_watch ON jobs(origin, path, action, created, id) WHERE state = 'pending'")
                database.execute("CREATE INDEX jobs_direct_sites ON jobs(site, created, id) WHERE state = 'pending' AND delivery = 'direct'")
                database.execute(
                    "INSERT INTO jobs VALUES (?, ?, ?, ?, 'pending', ?, ?, NULL, 'manual', NULL)",
                    ("b" * 32, "https://example.com", "check", "/api", time.time(), time.time() + 60),
                )
            self.assertEqual(queue_store.peek()["id"], "b" * 32)
            indexes = database.execute("PRAGMA index_list(jobs)").fetchall()
            self.assertFalse(any(row[1] in ("jobs_pending_watch", "jobs_direct_sites") for row in indexes))
            self.assertEqual(database.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertIsNotNone(queue_store.claim("b" * 32))
            self.assertTrue(queue_store.finish("b" * 32, {"status": 200}))
            self.assertEqual(database.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        finally:
            database.close()

    def test_non_loopback_http_is_limited_to_saved_site_actions(self):
        for action in ("cookies", "inspect"):
            with self.subTest(action=action):
                job = queue_store.request("http://intranet.example:8080", action, "/account")
                self.assertEqual(job["origin"], "http://intranet.example:8080")
                self.assertEqual(queue_store.peek("http://INTRANET.example:8080")["id"], job["id"])
                self.assertTrue(queue_store.reject(job["id"]))
        self.assertEqual(queue_store.request("intranet.example", "cookies")["origin"], "https://intranet.example")
        for action in ("open", "check", "count"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                queue_store.request("http://intranet.example", action)
        for action in ("cookies", "inspect", "open", "check", "count"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                queue_store.request("ftp://intranet.example", action)
        self.assertEqual(queue_store.request("http://127.0.0.1:8080", "check")["origin"], "http://127.0.0.1:8080")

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

    def test_direct_claim_and_timeout_cancellation_are_atomic(self):
        for _ in range(8):
            job = queue_store.request("example.com", "check", "/api", delivery="direct")
            barrier = threading.Barrier(2)

            def claim():
                barrier.wait()
                return queue_store.claim(job["id"])

            def cancel():
                barrier.wait()
                return queue_store.cancel_unclaimed_direct(job["id"])

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                claiming = executor.submit(claim)
                cancelling = executor.submit(cancel)
                claimed = claiming.result()
                cancelled = cancelling.result()
            self.assertEqual(cancelled["id"], job["id"])
            if claimed is None:
                self.assertEqual(cancelled["state"], "unavailable")
                self.assertEqual(queue_store.result(job["id"])["state"], "unavailable")
            else:
                self.assertEqual(cancelled["state"], "claimed")
                self.assertTrue(queue_store.finish(job["id"], {"status": 204}))

    def test_abandoned_direct_job_expires_before_claim(self):
        job = queue_store.request("example.com", "check", "/api", delivery="direct")
        self.assertEqual(job["expiresInSeconds"], 12)
        database = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        try:
            with database:
                database.execute("UPDATE jobs SET expires = ? WHERE id = ?", (time.time() - 1, job["id"]))
        finally:
            database.close()
        site = {"scheme": "https", "hostname": "example.com"}
        self.assertIsNone(queue_store.watch_sites([site], timeout=0))
        self.assertIsNone(queue_store.claim(job["id"]))
        self.assertEqual(queue_store.result(job["id"])["state"], "expired")

    def test_unexpected_failure_logs_codes_without_request_data(self):
        failure = sqlite3.OperationalError("secret URL and cookie")
        failure.sqlite_errorcode = 5
        failure.sqlite_errorname = "SQLITE_BUSY"
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "browser_request", "arguments": {"host": "example.com", "path": "/secret"},
        }}
        output = io.StringIO()
        with patch.object(queue_store, "request", side_effect=failure), contextlib.redirect_stderr(output):
            response = mcp_server.dispatch(message)
        self.assertEqual(response["error"]["code"], -32603)
        self.assertIn("OperationalError", output.getvalue())
        self.assertIn("sqlite_errorname=SQLITE_BUSY", output.getvalue())
        self.assertNotIn("secret", output.getvalue())
        self.assertNotIn("example.com", output.getvalue())

    def test_concurrent_processes_migrate_and_finish_direct_jobs(self):
        database = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        try:
            with database:
                database.execute(
                    "CREATE TABLE jobs (id TEXT PRIMARY KEY, origin TEXT NOT NULL, action TEXT NOT NULL, "
                    "path TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, result TEXT)"
                )
                database.execute(
                    "CREATE INDEX jobs_pending_watch ON jobs(origin, path, action, created, id) WHERE state = 'pending'"
                )
        finally:
            database.close()
        worker = """
import os
import sqlite3
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import queue_store
for index in range(40):
    job = queue_store.request('example.com', 'check', '/api', delivery='direct')
    if index % 3 == 0:
        if queue_store.cancel_unclaimed_direct(job['id'])['state'] != 'unavailable':
            raise RuntimeError('cancel failed')
    elif index % 3 == 1:
        if queue_store.claim(job['id']) is None:
            raise RuntimeError('claim failed')
        if not queue_store.finish(job['id'], {'status': 200}):
            raise RuntimeError('finish failed')
    else:
        connection = sqlite3.connect(Path(os.environ['BROWSER_IDENTITY_DATA_DIR']) / 'queue.sqlite3', timeout=10)
        with connection:
            connection.execute('UPDATE jobs SET expires = ? WHERE id = ?', (time.time() - 1, job['id']))
        connection.close()
        if queue_store.result(job['id'])['state'] != 'expired':
            raise RuntimeError('expiration failed')
"""
        processes = [
            subprocess.Popen([sys.executable, "-B", "-c", worker, str(HERE)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for _ in range(6)
        ]
        for process in processes:
            stdout, stderr = process.communicate(timeout=40)
            self.assertEqual(process.returncode, 0, (stdout + stderr).decode("utf-8", errors="replace"))
        database = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        try:
            self.assertEqual(database.execute("SELECT count(*) FROM jobs").fetchone()[0], 240)
            self.assertEqual(database.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        finally:
            database.close()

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

    def test_inspect_metadata_supports_tabs_and_unavailable_counts(self):
        values = [
            {"cookieCount": 3, "httpOnlyCookieCount": 2, "localStorageCount": 4, "sessionStorageCount": 1, "storageSource": "existing_tab"},
            {"cookieCount": 0, "httpOnlyCookieCount": 0, "localStorageCount": 2, "sessionStorageCount": None, "storageSource": "temporary_tab"},
            {"cookieCount": None, "httpOnlyCookieCount": None, "localStorageCount": None, "sessionStorageCount": None, "storageSource": "unavailable"},
        ]
        for value in values:
            with self.subTest(value=value):
                job = queue_store.request("example.com", "inspect")
                queue_store.claim(job["id"])
                self.assertTrue(queue_store.finish(job["id"], value))
                self.assertEqual(queue_store.result(job["id"])["result"], value)

    def test_cookie_only_request_validates_scope_and_count_metadata(self):
        job = queue_store.request("example.com", "cookies", "/account")
        self.assertEqual(job["origin"], "https://example.com")
        self.assertEqual(job["path"], "/account")
        self.assertEqual(queue_store.request("example.com", "cookies")["path"], "/")
        with self.assertRaises(ValueError):
            queue_store.request("example.com", "cookies", "//evil.example/")
        queue_store.claim(job["id"])
        for value in (
            {"cookieCount": 1, "httpOnlyCookieCount": 2},
            {"cookieCount": -1, "httpOnlyCookieCount": 0},
            {"cookieCount": True, "httpOnlyCookieCount": 0},
            {"cookieCount": 1, "httpOnlyCookieCount": 0, "cookieNames": ["secret"]},
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                queue_store.finish(job["id"], value)
        result = {"cookieCount": 2, "httpOnlyCookieCount": 1}
        self.assertTrue(queue_store.finish(job["id"], result))
        self.assertEqual(queue_store.result(job["id"])["result"], result)
        unavailable = queue_store.request("example.com", "cookies")
        queue_store.claim(unavailable["id"])
        self.assertTrue(queue_store.finish(unavailable["id"], {"cookieCount": None, "httpOnlyCookieCount": None}))

    def test_inspect_metadata_rejects_inconsistent_counts_and_extra_fields(self):
        job = queue_store.request("example.com", "inspect")
        queue_store.claim(job["id"])
        value = {"cookieCount": 2, "httpOnlyCookieCount": 1, "localStorageCount": 0, "sessionStorageCount": None, "storageSource": "temporary_tab"}
        changes = [
            {"httpOnlyCookieCount": 3},
            {"cookieCount": -1},
            {"localStorageCount": True},
            {"sessionStorageCount": 0},
            {"storageSource": "other"},
            {"cookieNames": ["secret"]},
        ]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                queue_store.finish(job["id"], {**value, **change})
        self.assertEqual(queue_store.result(job["id"])["state"], "claimed")
        self.assertTrue(queue_store.finish(job["id"], value))

    def test_completed_legacy_inspection_remains_readable(self):
        job = queue_store.request("example.com", "inspect")
        old_result = {"cookieVisible": True, "localStorageCount": 2, "sessionStorageCount": 1}
        database = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        try:
            with database:
                database.execute(
                    "UPDATE jobs SET state = 'completed', result = ? WHERE id = ?",
                    (json.dumps(old_result), job["id"]),
                )
        finally:
            database.close()
        response = mcp_server._call_tool({"name": "browser_action_result", "arguments": {"id": job["id"]}})
        self.assertEqual(json.loads(response["content"][0]["text"])["result"], old_result)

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

    def test_browser_request_completes_from_watch_and_timeout_preserves_one_id(self):
        site = {"scheme": "https", "hostname": "example.com"}

        def browser_receiver():
            job = queue_store.watch_sites([site], timeout=2)
            self.assertIsNotNone(job)
            self.assertIsNotNone(queue_store.claim(job["id"]))
            self.assertTrue(queue_store.finish(job["id"], {"status": 200, "count": 3}))
            return job["id"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            receiver = executor.submit(browser_receiver)
            with patch.object(mcp_server, "BROWSER_REQUEST_WAIT_SECONDS", 2):
                response = mcp_server._call_tool({"name": "browser_request", "arguments": {"host": "example.com", "path": "/items", "result": "count"}})
            completed = json.loads(response["content"][0]["text"])
            self.assertEqual(completed["id"], receiver.result())
        self.assertEqual(completed["state"], "completed")
        self.assertEqual(completed["result"], {"status": 200, "count": 3})
        with patch.object(mcp_server, "BROWSER_REQUEST_WAIT_SECONDS", 0):
            response = mcp_server._call_tool({"name": "browser_request", "arguments": {"host": "example.com", "path": "/other"}})
        unavailable = json.loads(response["content"][0]["text"])
        self.assertEqual(unavailable["state"], "unavailable")
        self.assertEqual(unavailable["action"], "check")
        self.assertIn("未执行", unavailable["nextStep"])
        self.assertEqual(queue_store.result(unavailable["id"])["state"], "unavailable")
        self.assertIsNone(queue_store.watch_sites([site], timeout=0))
        database = sqlite3.connect(Path(self.directory.name) / "queue.sqlite3")
        try:
            self.assertEqual(database.execute("SELECT count(*) FROM jobs WHERE path = '/other'").fetchone()[0], 1)
        finally:
            database.close()
        with self.assertRaises(ValueError):
            mcp_server._call_tool({"name": "browser_request", "arguments": {"host": "example.com", "path": None}})

    def test_browser_request_accepts_full_url_and_preserves_query(self):
        examples = (
            ("https://EXAMPLE.com:443", "https://example.com", "/"),
            ("https://example.com?key=%2F&key=hello+world#ignored", "https://example.com", "/?key=%2F&key=hello+world"),
            ("https://example.com/api%2Fv1?x=1&x=2#part", "https://example.com", "/api%2Fv1?x=1&x=2"),
            ("http://127.0.0.1:8080/api", "http://127.0.0.1:8080", "/api"),
        )
        for url, expected_origin, expected_path in examples:
            with self.subTest(url=url), patch.object(mcp_server, "BROWSER_REQUEST_WAIT_SECONDS", 0):
                response = mcp_server._call_tool({"name": "browser_request", "arguments": {"url": url}})
                job = json.loads(response["content"][0]["text"])
                self.assertEqual(job["origin"], expected_origin)
                self.assertEqual(job["path"], expected_path)
                self.assertEqual(job["state"], "unavailable")

        invalid_arguments = (
            {},
            {"url": "example.com/api"},
            {"url": "ftp://example.com/api"},
            {"url": "http://example.com/api"},
            {"url": "https://user:password@example.com/api"},
            {"url": "https://example.com/api", "host": "example.com", "path": "/api"},
            {"url": "https://example.com/api", "host": "example.com"},
            {"url": "https://example.com/api", "path": "/api"},
            {"url": None},
            {"host": "example.com"},
            {"path": "/api"},
        )
        for arguments in invalid_arguments:
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                mcp_server._call_tool({"name": "browser_request", "arguments": arguments})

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
        manifest = json.loads((HERE.parent / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(replies[0]["result"]["serverInfo"]["version"], manifest["version"])
        request = json.loads(replies[1]["result"]["content"][0]["text"])

        direct = queue_store.request("example.com", "check", "/api", delivery="direct")
        operations = [
            {"op": "peek", "origin": "https://example.com"},
            {"op": "watch_sites", "sites": [{"scheme": "https", "hostname": "example.com"}]},
            {"op": "claim", "id": direct["id"]},
            {"op": "finish", "id": direct["id"], "result": {"status": 204}},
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
        self.assertEqual(responses[1]["job"]["id"], direct["id"])
        self.assertEqual(responses[2]["job"]["id"], direct["id"])
        self.assertEqual(responses[3], {"ok": True})
        self.assertEqual(responses[4]["job"]["path"], "/api")
        self.assertEqual(responses[5], {"ok": True})
        self.assertEqual(queue_store.result(request["id"])["result"], {"status": 204})


if __name__ == "__main__":
    unittest.main()
