import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from capkit.mcp_stdio import Server, run_child
srv = Server("long", "1")


@srv.tool("long", "runs a long child", {"type": "object", "properties": {"marker": {"type": "string"}}})
def long(args, ctx):
    run_child(["sh", "-c", f"sleep 300 # {args['marker']}"], ctx, timeout=600)
    return {"done": True}


@srv.tool("short_timeout", "child longer than its timeout", {"type": "object", "properties": {"marker": {"type": "string"}}})
def short_timeout(args, ctx):
    run_child(["sh", "-c", f"sleep 300 # {args['marker']}"], ctx, timeout=1)
    return {"done": True}


srv.serve()
