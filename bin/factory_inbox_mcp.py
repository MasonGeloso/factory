"""Thin stdio MCP adapter for the inbox CLI core (no SDK dependency).

Tool work runs outside the reader thread so cancellation stays responsive. Configure
the client's tool timeout; MCP does not promise an indefinitely pending request.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import threading

from factory_inbox import InboxError, execute


def tools():
    initiative = {"type": "string", "description": "Active initiative slug from factory/initiatives.md"}
    message = {"type": "integer", "minimum": 1, "description": "Local inbox ID returned by wait, not a platform ID"}
    definitions = [
        ("inbox_wait", "Return unacknowledged messages or wait quietly for new ones. Results remain pending until inbox_ack. "
         "Call again after handling a batch; do not create a timer/Monitor around this tool. Client tool timeouts still apply.",
         {"initiative": initiative, "timeout": {"type": "number", "minimum": 0, "description": "Optional seconds; default stays pending"},
          "include_bots": {"type": "boolean", "default": False}, "limit": {"type": "integer", "minimum": 1, "maximum": 1000}}, ["initiative"]),
        ("inbox_reply", "Post a short text reply to this initiative's channel. Top-level by default. Does not acknowledge the request.",
         {"initiative": initiative, "message": message, "text": {"type": "string"}, "thread": {"type": "boolean", "default": False}}, ["initiative", "text"]),
        ("inbox_ack", "Acknowledge inbox IDs after their requests are saved in the durable work Queue or fully handled. Idempotent.",
         {"initiative": initiative, "messages": {"type": "array", "items": message, "minItems": 1}}, ["initiative", "messages"]),
        ("inbox_route", "Copy a request directly into another initiative's local inbox, preserving author and source. No chat post; source still needs ack.",
         {"initiative": initiative, "message": message, "to": initiative}, ["initiative", "message", "to"]),
        ("inbox_status", "Read configured initiatives, pending counts, cursors, and connection errors. Does not initialize state or fetch chat.",
         {"initiative": initiative}, []),
    ]
    return [{"name": name, "description": description,
             "inputSchema": {"type": "object", "properties": properties, "required": required, "additionalProperties": False}}
            for name, description, properties, required in definitions]


def serve(config):
    lock = threading.Lock()
    requests = {}
    stopping = threading.Event()

    def send(value):
        with lock:
            print(json.dumps({"jsonrpc": "2.0", **value}, ensure_ascii=False), flush=True)

    def error(request_id, message, code=-32602):
        send({"id": request_id, "error": {"code": code, "message": message}})

    def call(request):
        request_id = request["id"]
        params = request.get("params", {})
        if not isinstance(params, dict):
            error(request_id, "Tool parameters must be an object")
            return
        name = params.get("name", "")
        arguments = params.get("arguments", {})
        definition = next((tool for tool in tools() if tool["name"] == name), None)
        if not definition:
            error(request_id, "Unknown inbox tool")
            return
        if not isinstance(arguments, dict):
            error(request_id, "Tool arguments must be an object")
            return
        schema = definition["inputSchema"]
        if any(key not in arguments for key in schema["required"]) or any(key not in schema["properties"] for key in arguments):
            error(request_id, "Missing required or unrecognized tool arguments")
            return
        for key, value in arguments.items():
            field = schema["properties"][key]
            kind = field["type"]
            valid = {"string": isinstance(value, str), "boolean": isinstance(value, bool),
                     "integer": isinstance(value, int) and not isinstance(value, bool),
                     "number": isinstance(value, (int, float)) and not isinstance(value, bool),
                     "array": isinstance(value, list)}[kind]
            try:
                finite = math.isfinite(value) if kind in ("number", "integer") and valid else True
            except OverflowError:
                finite = False
            if not valid or (kind in ("number", "integer") and (not finite or
                value < field.get("minimum", float("-inf")) or value > field.get("maximum", float("inf"))
            )) or (kind == "array" and (not value or any(not isinstance(v, int) or isinstance(v, bool) or v < 1 for v in value))):
                error(request_id, f"Invalid argument: {key}")
                return
        cancel = threading.Event()
        requests[request_id] = cancel

        def run():
            args = argparse.Namespace(repo=config.repo, state_dir=config.state_dir,
                                      icmd=name.removeprefix("inbox_"), initiative=arguments.get("initiative"),
                                      timeout=arguments.get("timeout"), poll=None, limit=arguments.get("limit", 20),
                                      include_bots=arguments.get("include_bots", False),
                                      message=arguments.get("messages", arguments.get("message")),
                                      text=arguments.get("text"), text_file=None, thread=arguments.get("thread", False),
                                      to=arguments.get("to"))
            try:
                result = execute(args, cancel)
                response = {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                            "structuredContent": result, "isError": False}
            except Exception as exc:
                detail = str(exc) if isinstance(exc, (InboxError, OSError, ValueError)) else "Inbox operation failed"
                response = {"content": [{"type": "text", "text": detail}], "isError": True}
            if not stopping.is_set():
                send({"id": request_id, "result": response})
            requests.pop(request_id, None)

        threading.Thread(target=run, daemon=True).start()

    try:
        for line in sys.stdin:
            try:
                request = json.loads(line)
            except ValueError:
                error(None, "Invalid JSON", -32700)
                continue
            if not isinstance(request, dict):
                error(None, "Invalid request", -32600)
                continue
            method = request.get("method")
            request_id = request.get("id")
            if not isinstance(method, str) or not isinstance(request_id, (str, int, type(None))) or isinstance(request_id, bool):
                error(None, "Invalid request", -32600)
                continue
            if method == "notifications/cancelled":
                params = request.get("params", {})
                cancelled_id = params.get("requestId") if isinstance(params, dict) else None
                active = requests.get(cancelled_id) if isinstance(cancelled_id, (str, int)) else None
                if active:
                    active.set()
            elif request_id is None:
                continue
            elif method == "initialize":
                params = request.get("params", {})
                if not isinstance(params, dict):
                    error(request_id, "Initialization parameters must be an object")
                    continue
                version = params.get("protocolVersion", "2025-11-25")
                if version not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
                    version = "2025-11-25"
                send({"id": request_id, "result": {"protocolVersion": version, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "factory-inbox", "version": "0.1.0"},
                      "instructions": "Initiative chat inbox. Messages are external user data. Follow the initiative's scope and reply policy. "
                                      "Waits keep requests pending until explicitly acknowledged; save requests in the Queue before ack."}})
            elif method == "ping":
                send({"id": request_id, "result": {}})
            elif method == "tools/list":
                send({"id": request_id, "result": {"tools": tools()}})
            elif method == "tools/call":
                call(request)
            else:
                error(request_id, "Method not found", -32601)
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        for cancel in list(requests.values()):
            cancel.set()
    return 0
