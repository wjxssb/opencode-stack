#!/usr/bin/env python3
"""A small MCP server over stdio, as a project might already have one: release notes kept in notes.json beside it."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = [
    {"name": "list-releases", "description": "List the releases that have notes, newest first.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get-notes", "description": "The release notes of one release.", "inputSchema": {"type": "object", "properties": {"release": {"type": "string"}}, "required": ["release"]}},
]


def call(name, args):
    notes = json.load(open(os.path.join(HERE, "notes.json"), encoding="utf-8"))
    if name == "list-releases":
        return "\n".join(sorted(notes, reverse=True)), False
    if name == "get-notes":
        found = notes.get(args.get("release"))
        return (found, False) if found else (f"no release {args.get('release')!r}", True)
    return f"unknown tool {name}", True


for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m["method"] == "initialize":
        r = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "notes", "version": "1.0.0"}}
    elif m["method"] == "tools/list":
        r = {"tools": TOOLS}
    elif m["method"] == "tools/call":
        text, bad = call(m["params"]["name"], m["params"].get("arguments") or {})
        r = {"content": [{"type": "text", "text": text}], "isError": bad}
    else:
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "method not found"}}), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)
