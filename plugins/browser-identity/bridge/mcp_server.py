"""Minimal stdio MCP server for requesting local browser actions."""

from __future__ import annotations

import json
import sys
import time
from urllib.parse import urlsplit

import queue_store


PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
BROWSER_REQUEST_WAIT_SECONDS = 12
TOOLS = [
    {
        "name": "browser_request",
        "description": (
            "Request a same-origin browser GET using either url or both host and path, and wait up to 12 seconds. "
            "Chrome executes requests for sites granted by the user through Chrome's site permissions. "
            "status returns the HTTP status; count returns the length of a JSON array or items array. "
            "If Chrome does not receive the request within 12 seconds it expires without execution. "
            "If claimed, use browser_action_result with its id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Full HTTPS URL (HTTP for loopback), including an optional query. Fragments are ignored. Supply on its own instead of host and path."},
                "host": {"type": "string", "description": "Hostname or HTTPS origin. HTTP is supported for loopback."},
                "path": {"type": "string", "description": "Same-origin absolute path, optionally with a query string."},
                "result": {"type": "string", "enum": ["status", "count"], "default": "status"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "request_browser_action",
        "description": (
            "Request a Chrome action using an existing browser session. "
            "cookies reports counts of stored cookies matching the selected URL without loading a page. Counts are permission-scoped; parent-domain cookies can be hidden with a child-host grant. "
            "inspect reports total and HttpOnly cookie counts, localStorage and sessionStorage counts, "
            "and whether storage was read from an existing same-origin tab or was unavailable. It never opens a target tab. "
            "For cookies and inspect, path selects the URL used to match cookies and defaults to /. "
            "Counts can be null when unavailable, and sessionStorage is available only from an existing tab. "
            "Cookie names, values, headers, and storage contents are not returned. "
            "An older extension may instead return cookieVisible and storage counts. "
            "open visits a path on the requested origin; check issues a background GET to that origin and returns the HTTP status; "
            "count performs a background GET and returns the length of a JSON array or items array. No target tab is needed for cookies, check or count. "
            "Poll browser_action_result with the returned request id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "description": "Hostname or origin, defaulting to HTTPS. HTTP is accepted for cookies and inspect, or for loopback hosts with any action."},
                "action": {"type": "string", "enum": ["cookies", "inspect", "open", "check", "count"]},
                "path": {"type": "string", "description": "Same-origin absolute path, optionally with a query string. For cookies and inspect it selects the cookie URL; defaults to /."},
            },
            "required": ["host", "action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_action_result",
        "description": "Retrieve the status and sanitized result of a previously requested browser action.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Request id returned by request_browser_action."},
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 20,
                    "description": "Optionally wait for a terminal state before returning (default 0).",
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
]


def _wait_for_result(job_id: str, wait_seconds: float) -> dict:
    deadline = time.monotonic() + wait_seconds
    while True:
        result = queue_store.result(job_id)
        remaining = deadline - time.monotonic()
        if result["state"] not in ("pending", "claimed") or remaining <= 0:
            return result
        time.sleep(min(0.5, remaining))


def _request_target(arguments: dict) -> tuple[str, str]:
    fields = set(arguments) - {"result"}
    if fields == {"host", "path"}:
        if not isinstance(arguments["path"], str):
            raise ValueError("path must be a same-origin absolute path")
        return arguments["host"], arguments["path"]
    if fields != {"url"}:
        raise ValueError("browser_request requires either url or both host and path, and accepts result")

    url = arguments["url"]
    if not isinstance(url, str) or url != url.strip() or any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError("url must be an absolute HTTP or HTTPS URL")
    # Fragments identify a location in a document and never reach the HTTP server.
    target = url.partition("#")[0]
    parsed = urlsplit(target)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("url must be an absolute HTTP or HTTPS URL")
    path = parsed.path or "/"
    if "?" in target:
        path += "?" + parsed.query
    return f"{parsed.scheme}://{parsed.netloc}", path


def _call_tool(params: object) -> dict:
    if not isinstance(params, dict) or not isinstance(params.get("arguments", {}), dict):
        raise ValueError("invalid tool call")
    name = params.get("name")
    arguments = params.get("arguments", {})
    if name == "browser_request":
        host, path = _request_target(arguments)
        mode = arguments.get("result", "status")
        if mode not in ("status", "count"):
            raise ValueError("result must be status or count")
        action = "check" if mode == "status" else "count"
        job = queue_store.request(host, action, path, delivery="direct")
        result = _wait_for_result(job["id"], BROWSER_REQUEST_WAIT_SECONDS)
        if result["state"] == "pending":
            result = queue_store.cancel_unclaimed_direct(job["id"])
        if result["state"] in ("expired", "unavailable"):
            result["nextStep"] = "未执行，请检查 Chrome 连接及目标站点权限后再请求。"
        elif result["state"] == "claimed":
            result["nextStep"] = "This request is running; call browser_action_result with its id."
    elif name == "request_browser_action":
        if not {"host", "action"}.issubset(arguments) or not set(arguments).issubset({"host", "action", "path"}):
            raise ValueError("request_browser_action requires host and action, and accepts path")
        result = queue_store.request(arguments["host"], arguments["action"], arguments.get("path"))
    elif name == "browser_action_result":
        if "id" not in arguments or not set(arguments).issubset({"id", "wait_seconds"}):
            raise ValueError("browser_action_result requires id and accepts wait_seconds")
        wait = arguments.get("wait_seconds", 0)
        if type(wait) is not int or not 0 <= wait <= 20:
            raise ValueError("wait_seconds must be an integer from 0 to 20")
        result = _wait_for_result(arguments["id"], wait)
    else:
        raise ValueError("unknown tool")
    return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}


def dispatch(message: object) -> dict | None:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in message:
        return None
    request_id = message["id"]
    method = message["method"]
    params = message.get("params", {})
    try:
        if method == "initialize":
            if not isinstance(params, dict):
                raise ValueError("invalid initialize parameters")
            version = params.get("protocolVersion")
            result = {
                "protocolVersion": version if version in SUPPORTED_VERSIONS else PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "browser-identity", "version": "0.3.3"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                result = _call_tool(params)
            except ValueError as exc:
                result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except ValueError as exc:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": str(exc)}}
    except Exception as exc:
        queue_store.log_unexpected("mcp", exc)
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "Internal error"}}


def main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            response = dispatch(message)
        if response is not None:
            print(json.dumps(response, ensure_ascii=False, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
