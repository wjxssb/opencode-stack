"""Client of the V100 media worker over its forwarded Unix socket (HTTP/1.1, bearer token)."""
from __future__ import annotations

import http.client
import json
import os
import socket
import time


class WorkerError(Exception):
    def __init__(self, code, message, status=None, body=None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status, self.body = code, message, status, body


class _UnixConn(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.unix_path)
        self.sock = s


class WorkerClient:
    def __init__(self, socket_path, token_file, timeout=150):
        self.socket_path, self.token_file, self.timeout = socket_path, token_file, timeout

    def _token(self):
        mode = os.stat(self.token_file).st_mode & 0o777
        if mode & 0o077:
            raise WorkerError("TOKEN_MODE", f"{self.token_file} must be 0600")
        with open(self.token_file) as f:
            return f.read().strip()

    def request(self, method, path, body=None, headers=None, timeout=None, raw=False):
        try:
            c = _UnixConn(self.socket_path, timeout or self.timeout)
            h = {"Authorization": "Bearer " + self._token(), **(headers or {})}
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode()
                h["Content-Type"] = "application/json"
            c.request(method, path, body=body, headers=h)
            r = c.getresponse()
            data = r.read()
            c.close()
        except FileNotFoundError:
            raise WorkerError("WORKER_LINK_DOWN", f"no worker socket at {self.socket_path} (link unit down?)")
        except (ConnectionRefusedError, ConnectionResetError, BrokenPipeError) as e:
            raise WorkerError("WORKER_UNREACHABLE", repr(e))
        except socket.timeout:
            raise WorkerError("WORKER_TIMEOUT", f"{method} {path} timed out")
        if raw:
            return r.status, data
        obj = json.loads(data) if data else {}
        if r.status >= 400:
            e = obj.get("error") or {}
            raise WorkerError(e.get("code", f"HTTP_{r.status}"), e.get("message", ""), r.status, obj)
        return obj

    def health(self):
        return self.request("GET", "/health", timeout=10)

    def capabilities(self):
        return self.request("GET", "/v1/capabilities", timeout=15)

    def resources(self):
        return self.request("GET", "/v1/resources", timeout=30)

    def have_bundle(self, sha):
        status, _ = self.request("HEAD", f"/v1/bundles/{sha}", raw=True, timeout=15)
        return status == 200

    def put_bundle(self, sha, path):
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            return self.request("PUT", f"/v1/bundles/{sha}", body=f, headers={"Content-Length": str(size),
                                "Content-Type": "application/octet-stream"}, timeout=max(120, size / 2e6))

    def submit(self, spec, wait=0):
        return self.request("POST", f"/v1/inference?wait={wait}", body=spec, timeout=wait + 60)

    def job(self, job_id, wait=0, *, timeout=None):
        return self.request("GET", f"/v1/jobs/{job_id}?wait={wait}", timeout=timeout or wait + 60)

    def cancel(self, job_id, *, timeout=30):
        return self.request("POST", f"/v1/jobs/{job_id}/cancel", body={}, timeout=timeout)

    def hold(self, hold_id, session_id, ttl_s=120):
        return self.request("POST", "/v1/holds", body={"hold_id": hold_id, "session_id": session_id, "ttl_s": ttl_s}, timeout=15)

    def release_hold(self, hold_id):
        return self.request("DELETE", f"/v1/holds/{hold_id}", timeout=15)

    def unload(self):
        try:
            return self.request("POST", "/v1/unload", body={}, timeout=90)
        except WorkerError as e:
            if e.status == 409:
                return e.body
            raise

    def run(self, spec, bundle_sha, bundle_path, poll_s=30, on_state=None, deadline_s=7200, cancelled=lambda: False):
        """Upload the bundle if missing, submit, and follow the job to its end. A cancel stops it at any of these steps:
        before the upload, before the submit, and while the worker job runs (the worker is told, then followed to its end)."""
        gone = {"job_id": spec["job_id"], "state": "CANCELLED", "error": {"code": "CANCELLED", "message": "cancelled before it ran"}}
        if cancelled():
            return gone
        if not self.have_bundle(bundle_sha):
            if cancelled():
                return gone
            self.put_bundle(bundle_sha, bundle_path)
        if cancelled():
            return gone
        try:
            j = self.submit({**spec, "bundle_sha256": bundle_sha}, wait=0)
        except WorkerError as e:
            if e.code != "BUNDLE_MISSING":
                raise
            if cancelled():
                return gone
            self.put_bundle(bundle_sha, bundle_path)  # evicted between HEAD and POST
            if cancelled():
                return gone
            j = self.submit({**spec, "bundle_sha256": bundle_sha}, wait=0)
        t0 = time.monotonic()
        last = None
        cancel_until, attempts, told, missed = None, 0, False, 0

        def remaining():
            left = cancel_until - time.monotonic()
            if left <= 0:
                raise WorkerError("CANCEL_UNCONFIRMED", f"worker did not confirm stop of {j['job_id']}")
            return min(3., left)

        while j["state"] not in ("COMPLETED", "FAILED", "CANCELLED"):
            if cancel_until is None and cancelled():
                cancel_until = time.monotonic() + 12.
            if cancel_until is not None and not told and attempts < 3:
                attempts += 1
                timeout = remaining()
                try:
                    receipt = self.cancel(j["job_id"], timeout=timeout)
                    told = receipt.get("job_id") == j["job_id"]
                    if told and receipt.get("state") == "CANCELLED":
                        j = receipt
                        break
                except WorkerError:
                    # Retry only a cancel, and only after polling the existing job.
                    # Never resubmit inference as part of cancellation.
                    pass
            if on_state and (j["state"], j.get("busy_reason")) != last:
                last = (j["state"], j.get("busy_reason"))
                on_state(j)
            if time.monotonic() - t0 > deadline_s:
                raise WorkerError("JOB_DEADLINE", f"job {j['job_id']} still {j['state']} after {deadline_s} s")
            if cancel_until is None:
                j = self.job(j["job_id"], wait=poll_s)
            else:
                timeout = remaining()
                try:
                    observed = self.job(j["job_id"], wait=1, timeout=timeout)
                except WorkerError as exc:
                    missed += 1
                    if missed >= 3 or exc.code not in ("WORKER_TIMEOUT", "WORKER_UNREACHABLE", "WORKER_LINK_DOWN"):
                        raise WorkerError("CANCEL_UNCONFIRMED", f"cannot verify stop of {j['job_id']}: {exc.code}") from exc
                    time.sleep(min(.1 * missed, remaining()))
                    continue
                if observed.get("job_id") != j["job_id"]:
                    raise WorkerError("CANCEL_UNCONFIRMED", f"unrelated worker reply for {j['job_id']}")
                j = observed
        if on_state:
            on_state(j)
        return j
