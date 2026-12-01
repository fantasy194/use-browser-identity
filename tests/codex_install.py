"""Install the plugin into a disposable Codex home and verify actual MCP discovery."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from threading import Timer


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "browser-identity@browser-identity-local"


def discover(executable, environment):
    with subprocess.Popen(
        [executable, "app-server", "--stdio"],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    ) as server:
        def send(message):
            server.stdin.write(json.dumps(message) + "\n")
            server.stdin.flush()

        def request(request_id, method, params):
            send({"id": request_id, "method": method, "params": params})
            for line in server.stdout:
                response = json.loads(line)
                if response.get("id") == request_id:
                    if "error" in response:
                        raise RuntimeError(response["error"])
                    return response["result"]
            raise RuntimeError("Codex closed the transport before replying")

        deadline = Timer(45, server.kill)
        deadline.start()
        try:
            request(1, "initialize", {"clientInfo": {"name": "browser_identity_test", "version": "1.0"}})
            send({"method": "initialized"})
            status = request(2, "mcpServerStatus/list", {})
            entry = next(server for server in status["data"] if server.get("pluginId") == PLUGIN)
            assert set(entry["tools"]) == {"request_browser_action", "browser_action_result", "browser_request"}, entry
            properties = entry["tools"]["browser_request"]["inputSchema"]["properties"]
            assert set(properties["method"]["enum"]) == {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
            assert set(properties["body"]["type"]) == {"object", "array", "string", "number", "boolean", "null"}
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            deadline.cancel()


def main():
    cli = shutil.which("codex.exe") or shutil.which("codex")
    if not cli:
        raise SystemExit("Codex CLI required")
    directory = tempfile.TemporaryDirectory(prefix="browser-identity-codex-")
    try:
        environment = dict(os.environ, CODEX_HOME=directory.name)
        for args in (
            ["plugin", "marketplace", "add", str(ROOT)],
            ["plugin", "add", PLUGIN],
        ):
            result = subprocess.run([cli, *args], env=environment, capture_output=True, timeout=30)
            if result.returncode:
                raise RuntimeError(result.stderr.decode("utf-8", errors="replace"))
        discover(cli, environment)
    finally:
        # On Windows app-server's helpers may release their handles after it exits.
        for attempt in range(80):
            try:
                directory.cleanup()
                break
            except PermissionError:
                if attempt == 79:
                    raise
                time.sleep(0.25)
    print("PASS: installed in an isolated Codex home; app-server discovered all three MCP tools")


if __name__ == "__main__":
    main()
