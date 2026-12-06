"""Official ReMe0.4.1.13 AutoDream, private workspace, bounded transport."""
import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import time

BASE = Path(__file__).resolve().parent


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["preflight", "extract"])
    p.add_argument("run_dir")
    p.add_argument("--gate-url", required=True)
    p.add_argument("--key-file")
    a = p.parse_args()
    out = Path(a.run_dir).resolve() / "reme"
    workspace = out / "workspace"
    out.mkdir(parents=True, exist_ok=True)
    key = Path(a.key_file).read_text().strip() if a.mode == "extract" else "preflight-no-network"
    calls = []
    import httpx
    original_send = httpx.AsyncClient.send

    async def bounded_send(client, request, *args, **kwargs):
        if a.mode != "extract" or str(request.url) != a.gate_url + "/chat/completions":
            raise RuntimeError("network boundary denied")
        n = len(calls) + 1
        raw = await request.aread()
        (out / f"request-{n}.json").write_bytes(raw)
        entry = {"call": n, "request_sha256": hashlib.sha256(raw).hexdigest(), "started_at": time.time()}
        calls.append(entry)
        start = time.monotonic()
        response = await original_send(client, request, *args, **kwargs)
        body = await response.aread()
        (out / f"response-{n}.txt").write_bytes(body)
        entry.update(status=response.status_code, elapsed_ms=round((time.monotonic()-start)*1000,2))
        (out / "transport.json").write_text(json.dumps(calls, indent=2))
        return response

    httpx.AsyncClient.send = bounded_send
    # Do not load .env, CLI auto-discovery, production config or provider credentials.
    from reme import Application
    from reme.config import resolve_app_config
    cfg = resolve_app_config(workspace_dir=str(workspace), log_to_console=False, log_to_file=False, enable_logo=False,
                             timezone="UTC", language="zh")
    allowed = {"auto_dream", "read", "write", "edit", "frontmatter_read", "frontmatter_update", "node_search"}
    cfg["jobs"] = {k:v for k,v in cfg["jobs"].items() if k in allowed}
    cfg["jobs"]["auto_dream"]["steps"] = [s for s in cfg["jobs"]["auto_dream"]["steps"] if s["backend"] != "auto_tag_step"]
    cfg["service"] = {"backend":"http", "web_enabled":False,"mcp_enabled":False}
    cfg["plugins"], cfg["mcp_servers"], cfg["environment"] = [], {}, {}
    cfg["components"]["as_llm"] = {"default":{"backend":"openai","model":"qwen3.8-flash-next","stream":False,
        "context_size":32768,"max_retries":0,"credential":{"api_key":key,"base_url":a.gate_url},
        "parameters":{"max_tokens":3200,"thinking_enable":False,"temperature":0}}}
    cfg["components"]["agent_wrapper"] = {"default":{"backend":"agentscope","as_llm":"default","builtin_tools":False,
        "permission_mode":"bypass","react_config":{"max_iters":3},"model_config":{"max_retries":0},
        "context_config":{"trigger_ratio":0.9,"reserve_ratio":0.01,"tool_result_limit":16000}}}
    safe = json.loads(json.dumps(cfg))
    safe["components"]["as_llm"]["default"]["credential"]["api_key"]="<private-file-in-memory>"
    (out / "qualification-config.json").write_text(json.dumps(safe,ensure_ascii=False,indent=2))
    app = Application(**cfg)
    result = {"mode":a.mode,"version":importlib.metadata.version("reme-ai"),"agentscope":importlib.metadata.version("agentscope"),
              "source_commit":"084c02e43a885d5d42a36c39ce9bd78263c23247","transport_attempts":0,"status":"PREFLIGHT_PASS",
              "deviations":{"auto_tag":"disabled","background_cron_watch":"removed","max_units":1,"max_iters":3,"durable_job":"fixed external proxy binding"},
              "execution_authority":False}
    try:
        await app.start()
        # Force local provider/schema construction, without any provider request.
        app.context.components["as_llm"]["default"].initialize_model()
        if a.mode == "extract":
            packet = (Path(a.run_dir) / "shared-episodes.json").read_bytes()
            day = "2026-10-08"
            material = workspace / "daily" / day / "closed-episodes.md"
            material.parent.mkdir(parents=True,exist_ok=True)
            material.write_bytes(packet)  # exact same bytes as Tencent/custom input
            hint = (BASE / "extractor-contract.txt").read_text()
            start = time.monotonic()
            response = await asyncio.wait_for(app.run_job("auto_dream",date=day,hint=hint,scan_days=1,max_units=1),timeout=720)
            digest_files = [{"path":str(f.relative_to(workspace)),"text":f.read_text(),"sha256":hashlib.sha256(f.read_bytes()).hexdigest()}
                            for f in sorted((workspace/"digest").rglob("*.md"))]
            result.update(status="EXTRACTED_DRAFT" if response.success and digest_files else "FAIL_EMPTY_OR_JOB",
                          packet_sha256=hashlib.sha256(packet).hexdigest(),response=response.model_dump(mode="json"),assets=digest_files,
                          elapsed_ms=round((time.monotonic()-start)*1000,2))
    except Exception as e:
        result.update(status="FAIL",error_type=type(e).__name__,error_message=str(e)[:700])
    finally:
        await app.close()
        result["transport_attempts"] = len(calls)
        (out / (a.mode+"-result.json")).write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print(json.dumps({k:result[k] for k in ("mode","status","transport_attempts")}))
    if result["status"] == "FAIL":
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
