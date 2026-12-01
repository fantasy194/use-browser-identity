"""Local request queue shared by the MCP server and Chrome native host."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit


REQUEST_TTL_SECONDS = 300
DIRECT_TTL_SECONDS = 12
EXECUTION_GRACE_SECONDS = 30
RESULT_RETENTION_SECONDS = 86400
WATCH_TIMEOUT_SECONDS = 8
WATCH_POLL_INTERVAL_SECONDS = 0.25
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_ID = re.compile(r"[0-9a-f]{32}\Z")
REST_METHODS = ("HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
# Chrome limits native host messages to 1 MiB. Leave room for the frame envelope.
MAX_NATIVE_JOB_BYTES = 512 * 1024


def log_unexpected(component: str, error: Exception) -> None:
    """Log diagnostic types and codes without including request data."""
    details = [component, type(error).__name__]
    trace = error.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    if trace is not None:
        details.append(f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}")
    for field in ("errno", "winerror", "sqlite_errorcode"):
        value = getattr(error, field, None)
        if type(value) is int:
            details.append(f"{field}={value}")
    sqlite_name = getattr(error, "sqlite_errorname", None)
    if isinstance(sqlite_name, str) and re.fullmatch(r"SQLITE_[A-Z0-9_]+", sqlite_name):
        details.append(f"sqlite_errorname={sqlite_name}")
    try:
        if sys.stderr is not None:
            print("browser-identity: " + " ".join(details), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def normalize_origin(host: str, *, allow_http: bool = False) -> str:
    """Return the exact browser origin for a hostname or origin string."""
    if not isinstance(host, str) or not host or len(host) > 2048:
        raise ValueError("host must be a hostname or origin")
    if any(character.isspace() or ord(character) < 32 for character in host):
        raise ValueError("host must not contain whitespace or control characters")
    if "\\" in host:
        raise ValueError("host must not contain backslashes")
    source = host if "://" in host else "https://" + host
    try:
        parsed = urlsplit(source)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid host or port") from exc
    if (
        parsed.scheme not in ("https", "http")
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.netloc.endswith(":")
    ):
        raise ValueError("host must contain only a hostname, optional port, and scheme")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
        try:
            original_hostname = hostname
            hostname = hostname.encode("idna").decode("ascii").lower()
            original_labels = original_hostname.split(".")
            ascii_labels = hostname.split(".")
            if len(original_labels) != len(ascii_labels) or any(
                not raw.isascii() and encoded.encode("ascii").decode("idna").lower() != raw.lower()
                for raw, encoded in zip(original_labels, ascii_labels)
            ):
                raise ValueError("hostname must use an unambiguous IDNA spelling")
        except UnicodeError as exc:
            raise ValueError("invalid hostname") from exc
        labels = hostname.split(".")
        if (
            len(hostname) > 253
            or any(not _DNS_LABEL.fullmatch(label) for label in labels)
            or all(character in "0123456789." for character in hostname)
        ):
            raise ValueError("invalid hostname")
    else:
        hostname = address.compressed
    if parsed.scheme == "http" and not allow_http and not (
        hostname == "localhost" or (address is not None and address.is_loopback)
    ):
        raise ValueError("HTTP is only supported for loopback hosts")
    if address is not None and address.version == 6:
        hostname = f"[{hostname}]"
    default_port = 443 if parsed.scheme == "https" else 80
    port_suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{parsed.scheme}://{hostname}{port_suffix}"


def validate_path(path: str | None, *, allow_fragment: bool = False) -> str:
    if path is None:
        return "/"
    if (
        not isinstance(path, str)
        or len(path) > 4096
        or not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
        or ("#" in path and not allow_fragment)
        or any(ord(character) < 32 or ord(character) == 127 for character in path)
    ):
        raise ValueError("path must be a same-origin absolute path")
    return path


def _data_dir() -> Path:
    override = os.environ.get("BROWSER_IDENTITY_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "UseBrowserIdentity"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "use-browser-identity"


def _connection() -> sqlite3.Connection:
    directory = _data_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        directory.chmod(0o700)
    database = directory / "queue.sqlite3"
    connection = sqlite3.connect(database, timeout=10, isolation_level=None)
    try:
        if os.name != "nt":
            database.chmod(0o600)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                origin TEXT NOT NULL,
                action TEXT NOT NULL,
                path TEXT NOT NULL,
                state TEXT NOT NULL,
                created REAL NOT NULL,
                expires REAL NOT NULL,
                result TEXT,
                delivery TEXT NOT NULL DEFAULT 'manual',
                site TEXT
            )"""
        )
        for name, definition in (
            ("delivery", "TEXT NOT NULL DEFAULT 'manual'"), ("site", "TEXT"),
            ("method", "TEXT"), ("result_mode", "TEXT"), ("body", "TEXT"),
        ):
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(jobs)")}
            if name not in columns:
                try:
                    connection.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError:
                    if name not in {row["name"] for row in connection.execute("PRAGMA table_info(jobs)")}:
                        raise
        legacy_indexes = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name IN ('jobs_pending_watch', 'jobs_direct_sites')"
        ).fetchall()
        for row in legacy_indexes:
            connection.execute(f"DROP INDEX IF EXISTS {row['name']}")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS jobs_delivery_state_created ON jobs (delivery, state, created, id)"
        )
        connection.execute("CREATE INDEX IF NOT EXISTS jobs_state_expires ON jobs (state, expires)")
        return connection
    except Exception:
        connection.close()
        raise


def _maintain(connection: sqlite3.Connection, now: float) -> None:
    connection.execute(
        "UPDATE jobs SET state = 'unavailable', body = NULL WHERE state = 'awaiting_approval'"
    )
    connection.execute(
        """UPDATE jobs SET state = 'completed', result = ?, body = NULL
           WHERE state = 'claimed' AND delivery = 'rest' AND expires <= ?""",
        (json.dumps({"error": "outcome_unknown"}), now),
    )
    connection.execute(
        "UPDATE jobs SET state = 'expired', body = NULL WHERE state IN ('pending', 'claimed', 'awaiting_approval') AND expires <= ?",
        (now,),
    )
    connection.execute("DELETE FROM jobs WHERE expires <= ?", (now - RESULT_RETENTION_SECONDS,))


def _valid_id(job_id: str) -> bool:
    return isinstance(job_id, str) and bool(_ID.fullmatch(job_id))


def _job(row: sqlite3.Row) -> dict:
    job = {key: row[key] for key in ("id", "origin", "action", "path")}
    if row["action"] == "rest":
        job["method"] = row["method"]
        job["resultMode"] = row["result_mode"]
        if row["body"] is not None:
            job["body"] = row["body"]
    return job


def request(
    host: str, action: str, path: str | None = None, *, delivery: str = "manual",
    method: str | None = None, result_mode: str | None = None, body: str | None = None,
) -> dict:
    if action not in ("cookies", "inspect", "open", "check", "count", "rest"):
        raise ValueError("invalid action")
    if (
        delivery not in ("manual", "direct", "rest")
        or (delivery == "rest") != (action == "rest")
    ):
        raise ValueError("invalid delivery for action")
    if action == "rest":
        if method not in REST_METHODS or result_mode not in ("status", "count"):
            raise ValueError("invalid REST request")
        if method == "HEAD" and (body is not None or result_mode == "count"):
            raise ValueError("HEAD accepts neither a body nor count result")
        if body is not None and not isinstance(body, str):
            raise ValueError("body must be serialized JSON")
    elif method is not None or result_mode is not None or body is not None:
        raise ValueError("unexpected REST request parameters")
    origin = normalize_origin(host, allow_http=True)
    path = validate_path(path, allow_fragment=action == "open")
    parsed = urlsplit(origin)
    hostname = parsed.hostname
    if ":" in hostname:
        hostname = f"[{hostname}]"
    site = f"{parsed.scheme}://{hostname}" if delivery in ("direct", "rest") else None
    ttl = DIRECT_TTL_SECONDS if delivery in ("direct", "rest") else REQUEST_TTL_SECONDS
    now = time.time()
    job_id = uuid.uuid4().hex
    if action == "rest":
        job = {"id": job_id, "origin": origin, "action": action, "path": path, "method": method, "resultMode": result_mode}
        if body is not None:
            job["body"] = body
        try:
            size = len(json.dumps({"ok": True, "job": job}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        except UnicodeError as exc:
            raise ValueError("body contains invalid Unicode") from exc
        if size > MAX_NATIVE_JOB_BYTES:
            raise ValueError("request is too large for the browser bridge")
    connection = _connection()
    try:
        _maintain(connection, now)
        connection.execute(
            """INSERT INTO jobs (id, origin, action, path, state, created, expires, delivery, site, method, result_mode, body)
               VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)""",
            (job_id, origin, action, path, now, now + ttl, delivery, site, method, result_mode, body),
        )
    finally:
        connection.close()
    return {"id": job_id, "origin": origin, "action": action, "path": path, "state": "pending", "expiresInSeconds": ttl}


def result(job_id: str) -> dict:
    if not _valid_id(job_id):
        raise ValueError("invalid request id")
    connection = _connection()
    try:
        _maintain(connection, time.time())
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    finally:
        connection.close()
    if row is None:
        return {"id": job_id, "state": "not_found"}
    return _result_row(row)


def _result_row(row: sqlite3.Row) -> dict:
    response = {key: row[key] for key in ("id", "origin", "action", "path")}
    if row["action"] == "rest":
        response.update(method=row["method"], resultMode=row["result_mode"])
    response["state"] = row["state"]
    if row["result"] is not None:
        response["result"] = json.loads(row["result"])
    return response


def cancel_unclaimed_direct(job_id: str) -> dict:
    if not _valid_id(job_id):
        raise ValueError("invalid request id")
    connection = _connection()
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE jobs SET state = 'unavailable', body = NULL WHERE id = ? AND state = 'pending' AND delivery IN ('direct', 'rest')",
            (job_id,),
        )
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        connection.execute("COMMIT")
        return _result_row(row) if row else {"id": job_id, "state": "not_found"}
    except Exception:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def peek(origin: str | None = None, *, rest: bool = False) -> dict | None:
    if origin is not None:
        origin = normalize_origin(origin, allow_http=True)
    if type(rest) is not bool:
        raise ValueError("invalid REST capability")
    connection = _connection()
    try:
        _maintain(connection, time.time())
        sql = "SELECT * FROM jobs WHERE state = 'pending' AND delivery = 'manual'"
        arguments: list = []
        if origin is not None:
            sql += " AND origin = ?"
            arguments.append(origin)
        sql += " ORDER BY created, id LIMIT 1"
        row = connection.execute(sql, arguments).fetchone()
        return _job(row) if row else None
    finally:
        connection.close()


def _watch_sites(sites: object) -> set[str]:
    if not isinstance(sites, list):
        raise ValueError("invalid watch sites")
    validated = set()
    for site in sites:
        if not isinstance(site, dict) or set(site) != {"scheme", "hostname"}:
            raise ValueError("invalid watch site")
        scheme, hostname = site["scheme"], site["hostname"]
        if scheme not in ("http", "https") or not isinstance(hostname, str):
            raise ValueError("invalid watch site")
        origin = f"{scheme}://{hostname}"
        if normalize_origin(origin, allow_http=True) != origin or urlsplit(origin).port is not None:
            raise ValueError("invalid watch site")
        validated.add(origin)
    return validated


def watch_sites(sites: object, timeout: float = WATCH_TIMEOUT_SECONDS, *, rest: bool = False) -> dict | None:
    """Wait for a compatible direct request."""
    if type(rest) is not bool:
        raise ValueError("invalid REST capability")
    validated = _watch_sites(sites)
    deadline = time.monotonic() + timeout
    connection = _connection() if validated else None
    try:
        if validated:
            sql = """SELECT * FROM jobs INDEXED BY jobs_delivery_state_created
                WHERE state = 'pending' AND
                  ((delivery = 'direct') OR
                   (? = 1 AND delivery = 'rest' AND action = 'rest'))
                  AND expires > ? ORDER BY created, id LIMIT 1"""
        while True:
            if connection is not None:
                row = connection.execute(sql, (int(rest), time.time())).fetchone()
                if row is not None:
                    return _job(row)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(WATCH_POLL_INTERVAL_SECONDS, remaining))
    finally:
        if connection is not None:
            connection.close()


def claim(job_id: str) -> dict | None:
    if not _valid_id(job_id):
        return None
    connection = _connection()
    try:
        connection.execute("BEGIN IMMEDIATE")
        now = time.time()
        _maintain(connection, now)
        changed = connection.execute(
            "UPDATE jobs SET state = 'claimed', expires = max(expires, ?) WHERE id = ? AND state = 'pending'",
            (now + EXECUTION_GRACE_SECONDS, job_id),
        ).rowcount
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone() if changed else None
        connection.execute("COMMIT")
        return _job(row) if row else None
    except Exception:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def _valid_cookie_counts(total: object, http_only: object) -> bool:
    return (
        all(count is None or (type(count) is int and count >= 0) for count in (total, http_only))
        and (total is None or http_only is None or http_only <= total)
    )


def _validate_result(action: str, value: object, result_mode: str | None = None) -> dict:
    if not isinstance(value, dict):
        raise ValueError("invalid result")
    if set(value) == {"error"} and value["error"] in ("tab_changed", "failed"):
        return value
    if action == "rest" and set(value) == {"error"} and value["error"] in ("api_not_granted", "outcome_unknown"):
        return value
    if action == "rest" and result_mode == "count" and set(value) == {"status", "error"}:
        if value["error"] == "count_unavailable" and type(value["status"]) is int and 100 <= value["status"] <= 599:
            return value
    if action == "open" and set(value) == {"opened"} and value["opened"] is True:
        return value
    if (action == "check" or (action == "rest" and result_mode == "status")) and set(value) == {"status"}:
        status = value["status"]
        if type(status) is int and 100 <= status <= 599:
            return value
    if (action == "count" or (action == "rest" and result_mode == "count")) and set(value) == {"status", "count"}:
        status, count = value["status"], value["count"]
        if type(status) is int and 200 <= status <= 299 and type(count) is int and 0 <= count <= 1000000000:
            return value
    if action == "cookies" and set(value) == {"cookieCount", "httpOnlyCookieCount"}:
        if _valid_cookie_counts(value["cookieCount"], value["httpOnlyCookieCount"]):
            return value
    if action == "inspect" and set(value) == {
        "cookieCount", "httpOnlyCookieCount", "localStorageCount", "sessionStorageCount", "storageSource"
    }:
        total = value["cookieCount"]
        http_only = value["httpOnlyCookieCount"]
        local = value["localStorageCount"]
        session = value["sessionStorageCount"]
        source = value["storageSource"]
        if (
            _valid_cookie_counts(total, http_only)
            and all(count is None or (type(count) is int and count >= 0) for count in (local, session))
            and source in ("existing_tab", "temporary_tab", "unavailable")
            and (source == "existing_tab" or session is None)
        ):
            return value
    if action == "inspect" and set(value) == {"cookieVisible", "localStorageCount", "sessionStorageCount"}:
        counts = (value["localStorageCount"], value["sessionStorageCount"])
        if type(value["cookieVisible"]) is bool and all(
            count is None or (type(count) is int and 0 <= count <= 1000000000) for count in counts
        ):
            return value
    raise ValueError("invalid result for action")


def finish(job_id: str, value: object) -> bool:
    if not _valid_id(job_id):
        return False
    connection = _connection()
    try:
        connection.execute("BEGIN IMMEDIATE")
        _maintain(connection, time.time())
        row = connection.execute("SELECT action, result_mode FROM jobs WHERE id = ? AND state = 'claimed'", (job_id,)).fetchone()
        if row is None:
            connection.execute("COMMIT")
            return False
        clean_result = _validate_result(row["action"], value, row["result_mode"])
        connection.execute("UPDATE jobs SET state = 'completed', result = ?, body = NULL WHERE id = ?", (json.dumps(clean_result), job_id))
        connection.execute("COMMIT")
        return True
    except Exception:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def reject(job_id: str) -> bool:
    if not _valid_id(job_id):
        return False
    connection = _connection()
    try:
        _maintain(connection, time.time())
        changed = connection.execute(
            "UPDATE jobs SET state = 'rejected', body = NULL WHERE id = ? AND state IN ('pending', 'awaiting_approval')", (job_id,)
        ).rowcount
        return bool(changed)
    finally:
        connection.close()
