#!/usr/bin/python3
"""Drive the visual-sandbox MCP server over stdio, as OpenCode would. Saves images to OUT.

usage: drive.py OUT_DIR '[["tool", {args}], ...]'
"""
import base64, json, os, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
out = sys.argv[1]
steps = json.loads(sys.argv[2])
os.makedirs(out, exist_ok=True)
p = subprocess.Popen([sys.executable, "-B", os.path.join(HERE, "server.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
n = 0


def call(method, params):
    global n
    n += 1
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}) + "\n")
    p.stdin.flush()
    while True:
        msg = json.loads(p.stdout.readline())
        if msg.get("id") == n:
            return msg


call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "drive", "version": "0"}})
for i, (tool, args) in enumerate(steps):
    started = time.time()
    res = call("tools/call", {"name": tool, "arguments": args})["result"]
    shots = 0
    for part in res["content"]:
        if part["type"] == "image":
            path = os.path.join(out, f"{i:02d}-{tool}.png")
            open(path, "wb").write(base64.b64decode(part["data"]))
            shots += 1
            print(f"[{i}] {tool} image -> {path}")
        else:
            print(f"[{i}] {tool} {'ERROR ' if res.get('isError') else ''}{part['text'][:3000]}")
    print(f"    ({time.time() - started:.1f}s)")
p.stdin.close()
p.wait(timeout=30)
