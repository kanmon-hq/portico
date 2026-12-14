"""Ultra-lightweight mock external MCP server for Portico load benchmarks.

Implements a pure ASGI callable (zero framework overhead) supporting:
- GET /health -> 200 {"status": "ok"}
- POST /mcp   -> JSON-RPC 2.0 (initialize, tools/list, tools/call)
"""

from __future__ import annotations

import json
from typing import Any

_HEALTH_BODY = b'{"status":"ok"}'
_NOT_FOUND_BODY = b'{"error":"not found"}'
_JSON_HEADERS: list[tuple[bytes, bytes]] = [
    (b"content-type", b"application/json"),
]

_TOOLS_LIST_RESULT: dict[str, Any] = {
    "tools": [
        {
            "name": "ping",
            "description": "Benchmark ping tool",
            "inputSchema": {
                "type": "object",
                "properties": {"msg": {"type": "string"}},
            },
        }
    ]
}

_TOOLS_CALL_RESULT: dict[str, Any] = {
    "content": [{"type": "text", "text": "pong"}],
    "isError": False,
}

_INITIALIZE_RESULT: dict[str, Any] = {
    "protocolVersion": "2025-03-26",
    "capabilities": {},
    "serverInfo": {"name": "bench-mock-mcp", "version": "1.0.0"},
}


async def _send_json(send: Any, status: int, body: bytes) -> None:
    headers = [
        *_JSON_HEADERS,
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """Pure ASGI entrypoint for the benchmark mock MCP server."""
    scope_type = scope["type"]

    if scope_type == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
        return

    if scope_type != "http":
        return

    path = scope.get("path", "")
    method = scope.get("method", "GET")

    if method == "GET" and path == "/health":
        await _send_json(send, 200, _HEALTH_BODY)
        return

    if method == "POST" and path == "/mcp":
        chunks: list[bytes] = []
        while True:
            message = await receive()
            chunk = message.get("body", b"")
            if chunk:
                chunks.append(chunk)
            if not message.get("more_body", False):
                break

        raw_body = b"".join(chunks)
        try:
            payload = json.loads(raw_body) if raw_body else {}
        except json.JSONDecodeError:
            err = json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}).encode("utf-8")
            await _send_json(send, 400, err)
            return

        req_id = payload.get("id", 1)
        rpc_method = payload.get("method", "")

        if rpc_method == "tools/call":
            resp_obj = {"jsonrpc": "2.0", "id": req_id, "result": _TOOLS_CALL_RESULT}
        elif rpc_method == "tools/list":
            resp_obj = {"jsonrpc": "2.0", "id": req_id, "result": _TOOLS_LIST_RESULT}
        elif rpc_method == "initialize":
            resp_obj = {"jsonrpc": "2.0", "id": req_id, "result": _INITIALIZE_RESULT}
        else:
            resp_obj = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {rpc_method}"},
            }

        await _send_json(send, 200, json.dumps(resp_obj).encode("utf-8"))
        return

    await _send_json(send, 404, _NOT_FOUND_BODY)
