"""Only the owned MCP parent starts this private per-Location appliance."""
import hmac
import json
import os
from pathlib import Path
import socket
from oom_preference import prefer_worker_victim
# Set this before heavy imports or Redis spawn. Children inherit the score;
# the stdio parent and the native server keep their original preferences.
prefer_worker_victim()
import uvicorn
from fastapi.responses import JSONResponse
from cgci import daemon, emclient

token = os.environ["CGCI_API_TOKEN"]
project = Path(os.environ["CGCI_PROJECT_DIRECTORY"]).resolve()
lock = os.fstat(int(os.environ["CGCI_LOCK_FD"]))
expected_lock = (Path(os.environ["CGCI_STATE_DIR"]) / "owner.lock").stat()
if (lock.st_dev, lock.st_ino) != (expected_lock.st_dev, expected_lock.st_ino):
    raise RuntimeError("CIP_LOCATION_LOCK_CHANGED")

@daemon.app.middleware("http")
async def admission(request, call_next):
    if not hmac.compare_digest(request.headers.get("authorization", ""), "Bearer " + token):
        return JSONResponse({"error": "CIP_PRIVATE_DELEGATION_REQUIRED"}, status_code=401)
    scope = emclient.SESSION.set(request.headers.get("x-opencode-session-id"))
    try:
        return await call_next(request)
    finally:
        emclient.SESSION.reset(scope)

@daemon.app.on_event("startup")
async def reject_unrelated_registry():
    if any(Path(rec["path"]).resolve() != project for rec in daemon.registry.list_repos()):
        raise RuntimeError("CIP_REGISTRY_PROJECT_CHANGED")

sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.bind(("127.0.0.1", 0)); sock.listen(128)
endpoint = Path(os.environ["CGCI_ENDPOINT_FILE"])
with endpoint.open("x", encoding="utf-8") as output:
    os.chmod(endpoint, 0o600)
    json.dump({"schema": "opencode.cip.endpoint/v1", "pid": os.getpid(), "port": sock.getsockname()[1]}, output)
    output.flush(); os.fsync(output.fileno())
uvicorn.Server(uvicorn.Config(daemon.app, host="127.0.0.1", port=0, log_level="warning")).run(sockets=[sock])
