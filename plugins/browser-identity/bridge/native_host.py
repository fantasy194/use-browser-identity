"""Chrome Native Messaging endpoint for the local request queue."""

from __future__ import annotations

import json
import os
import struct
import sys

import queue_store


MAX_MESSAGE_BYTES = 4 * 1024 * 1024


def handle(message: object) -> dict:
    if not isinstance(message, dict):
        return {"ok": False, "error": "invalid_message"}
    operation = message.get("op")
    if operation == "watch_sites" and set(message) in ({"op", "sites"}, {"op", "sites", "rest"}):
        try:
            return {"ok": True, "job": queue_store.watch_sites(message["sites"], rest=message.get("rest", False))}
        except ValueError:
            return {"ok": False, "error": "invalid_message"}
    if operation == "peek" and set(message) in ({"op"}, {"op", "origin"}, {"op", "rest"}, {"op", "origin", "rest"}):
        if "origin" in message and not isinstance(message["origin"], str):
            return {"ok": False, "error": "invalid_message"}
        try:
            job = queue_store.peek(message.get("origin"), rest=message.get("rest", False))
        except ValueError:
            return {"ok": False, "error": "invalid_message"}
        return {"ok": True, "job": job}
    if operation == "claim" and set(message) == {"op", "id"}:
        job = queue_store.claim(message["id"])
        return {"ok": True, "job": job} if job else {"ok": False, "error": "not_available"}
    if operation == "finish" and set(message) == {"op", "id", "result"}:
        try:
            finished = queue_store.finish(message["id"], message["result"])
        except ValueError:
            return {"ok": False, "error": "invalid_result"}
        return {"ok": True} if finished else {"ok": False, "error": "not_available"}
    if operation == "reject" and set(message) == {"op", "id"}:
        return {"ok": True} if queue_store.reject(message["id"]) else {"ok": False, "error": "not_available"}
    return {"ok": False, "error": "invalid_message"}


def _read_exact(stream, size: int) -> bytes:
    chunks = []
    while size:
        chunk = stream.read(size)
        if not chunk:
            break
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def main() -> None:
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    source = sys.stdin.buffer
    destination = sys.stdout.buffer
    while True:
        header = _read_exact(source, 4)
        if len(header) != 4:
            return
        length = struct.unpack("<I", header)[0]
        if length > MAX_MESSAGE_BYTES:
            return
        payload = _read_exact(source, length)
        if len(payload) != length:
            return
        try:
            response = handle(json.loads(payload.decode("utf-8")))
        except (UnicodeError, json.JSONDecodeError):
            response = {"ok": False, "error": "invalid_message"}
        except Exception as exc:
            queue_store.log_unexpected("native", exc)
            response = {"ok": False, "error": "host_failure"}
        encoded = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        destination.write(struct.pack("<I", len(encoded)))
        destination.write(encoded)
        destination.flush()


if __name__ == "__main__":
    main()
