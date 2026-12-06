import os, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from capkit.mcp_stdio import Server
srv = Server("noisy", "1")


@srv.tool("noisy", "child reads stdin and writes stdout", {"type": "object", "properties": {}})
def noisy(args, ctx):
    # a child that would eat the protocol (reads stdin for 2 s) and pollute it (prints to stdout)
    r = subprocess.run(["sh", "-c", "echo GARBAGE-ON-STDOUT; timeout 2 cat; echo after"], capture_output=False, timeout=10)
    return {"child_rc": r.returncode, "stdin_is": os.readlink("/proc/self/fd/0")}


@srv.tool("lookup", "reads args['need'] and an internal table", {"type": "object", "properties": {"need": {"type": "string"}}})
def lookup(args, ctx):
    table = {"a": 1}
    return {"v": table[args["need"]]}  # missing 'need' = caller's mistake; an unknown table key = a defect


srv.serve()
