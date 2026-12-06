"""Bounded loopback publication for an exact, isolated Hindsight container.

No Docker/network mutation; no request/token/body/error logging. Every request
revalidates container identity before it is forwarded and after its response, from
a docker inspect at most IDENTITY_TTL_S old. The API retains responsibility for
authentication.
"""
from __future__ import annotations
import http.client
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import ipaddress
import json
import re
import signal
import socket
import subprocess
import threading
import time
from urllib.parse import unquote,urlsplit

MAX_BYTES=8_000_000


def validate_config(cfg):
    value=dict(cfg)
    if value.get('listen_host','127.0.0.1')!='127.0.0.1':raise ValueError('relay_loopback_required')
    for k in ('listen_port','target_port'):
        if type(value.get(k)) is not int or not 1<=value[k]<=65535:raise ValueError('relay_port_invalid')
    if not re.fullmatch('[0-9a-f]{64}',value.get('container_id','')):raise ValueError('relay_container_id_required')
    if not re.fullmatch('sha256:[0-9a-f]{64}',value.get('image_id','')):raise ValueError('relay_image_id_required')
    if not re.fullmatch('[A-Za-z0-9_.-]{1,128}',value.get('network','')):raise ValueError('relay_network_required')
    address=ipaddress.ip_address(value.get('target_ip',''))
    if address.version!=4 or not address.is_private or address.is_loopback or address.is_link_local:raise ValueError('relay_private_container_ip_required')
    timeout=value.get('timeout_seconds',240)
    if type(timeout) not in (int,float) or not 0<timeout<=240:raise ValueError('relay_timeout_invalid')
    value['timeout_seconds']=timeout
    return value


def inspect_identity(cfg):
    template='{"id":{{json .Id}},"image":{{json .Image}},"running":{{json .State.Running}},"networks":{{json .NetworkSettings.Networks}}}'
    p=subprocess.run(['/usr/bin/docker','inspect','--format',template,cfg['container_id']],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=3,check=False)
    if p.returncode or len(p.stdout)>128_000:return False
    value=json.loads(p.stdout)
    return (value.get('id')==cfg['container_id'] and value.get('image')==cfg['image_id'] and value.get('running') is True
            and (value.get('networks',{}).get(cfg['network']) or {}).get('IPAddress')==cfg['target_ip'])


# One docker CLI child at a time, and a positive answer reused for IDENTITY_TTL_S (2026-10-30). Each check forked
# /usr/bin/docker inspect (~12-32 MB) inside the relay's MemoryMax=100M cgroup, twice per request with up to 8 requests
# at once; the relay was OOM-killed at 14:26:47 by a docker child and, through deliver's Requires=, restarted deliver.
IDENTITY_TTL_S=2.0


class IdentityCheck:
    """inspect_identity serialized behind one lock, its True answer reused for ``ttl`` seconds from when that inspect
    started. A False answer or an exception is never reused: the next caller inspects again."""
    def __init__(self,check=inspect_identity,ttl=IDENTITY_TTL_S,clock=time.monotonic):
        self.check,self.ttl,self.clock=check,ttl,clock
        self.lock=threading.Lock();self.ok_at=None
    def __call__(self,cfg):
        with self.lock:
            if self.ok_at is not None and 0<=self.clock()-self.ok_at<self.ttl:return True
            self.ok_at=None;started=self.clock()
            ok=self.check(cfg)
            if ok is True:self.ok_at=started
            return ok


def make_handler(cfg,identity_check=None):
    identity_check=IdentityCheck() if identity_check is None else identity_check
    class Handler(BaseHTTPRequestHandler):
        protocol_version='HTTP/1.0'
        def log_message(self,*args):pass
        def setup(self):
            super().setup();self.connection.settimeout(5)
            self.upstream=None;self.response=None;self.expired=threading.Event()
            def expire():
                self.expired.set()
                sockets=[self.connection,self.upstream.sock if self.upstream else None]
                try:sockets.append(self.response.fp.raw._sock)
                except AttributeError:pass
                for sock in sockets:
                    if sock is not None:
                        try:sock.shutdown(socket.SHUT_RDWR)
                        except OSError:pass
            self.timer=threading.Timer(cfg['timeout_seconds'],expire);self.timer.daemon=True;self.timer.start()
        def finish(self):
            self.timer.cancel()
            if self.upstream:self.upstream.close()
            try:super().finish()
            except OSError:pass
        def reply(self,status,value,content_type='application/json'):
            raw=value if isinstance(value,bytes) else json.dumps(value).encode()
            self.send_response(status);self.send_header('Content-Type',content_type);self.send_header('Content-Length',str(len(raw)));self.send_header('Connection','close');self.end_headers();self.wfile.write(raw);self.close_connection=True
        def route(self):
            try:
                u=urlsplit(self.path);decoded=unquote(u.path)
                if u.scheme or u.netloc or '\\' in decoded or any(x in ('.','..') for x in decoded.split('/')) or not (u.path=='/health' or u.path.startswith('/v1/default/')):
                    return self.reply(404,{'error':'relay_route_not_allowed'})
                if u.path=='/health' and self.command!='GET':return self.reply(405,{'error':'relay_method_not_allowed'})
                if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length',[]))>1 or len(self.headers.get_all('Authorization',[]))>1:
                    return self.reply(400,{'error':'relay_framing_rejected'})
                n=int(self.headers.get('Content-Length','0'))
                if not 0<=n<=MAX_BYTES:return self.reply(413,{'error':'relay_input_limit'})
                if not identity_check(cfg):return self.reply(503,{'error':'relay_identity_unavailable'})
                raw=self.rfile.read(n) if n else None
                if n and len(raw)!=n:raise ValueError('short_request')
                if self.expired.is_set():raise TimeoutError()
                self.upstream=http.client.HTTPConnection(cfg['target_ip'],cfg['target_port'],timeout=cfg['timeout_seconds'])
                headers={k:self.headers[k] for k in ('Authorization','Content-Type','X-Engmem-Job-ID') if self.headers.get(k) is not None}
                self.upstream.request(self.command,self.path,body=raw,headers=headers)
                response=self.upstream.getresponse();self.response=response;body=response.read(MAX_BYTES+1)
                if self.expired.is_set():raise TimeoutError()
                if len(body)>MAX_BYTES:return self.reply(502,{'error':'relay_response_limit'})
                if not identity_check(cfg):return self.reply(503,{'error':'relay_identity_changed'})
                if response.status>=500:return self.reply(response.status,{'error':'relay_upstream_unavailable'})
                return self.reply(response.status,body,response.getheader('Content-Type','application/json'))
            except (OSError,ValueError,TimeoutError,http.client.HTTPException,subprocess.SubprocessError):
                try:self.reply(504 if self.expired.is_set() else 503,{'error':'relay_unavailable'})
                except OSError:pass
        do_GET=route;do_POST=route;do_PATCH=route;do_PUT=route;do_DELETE=route
    return Handler


class RelayServer(ThreadingHTTPServer):
    daemon_threads=True
    # Rebind a restarted relay over TIME_WAIT; Linux still refuses a second listener.
    allow_reuse_address=True
    def __init__(self,address,handler):
        self.slots=threading.BoundedSemaphore(8)
        super().__init__(address,handler)
    def process_request(self,request,client_address):
        if not self.slots.acquire(blocking=False):
            try:request.settimeout(.2);request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:pass
            finally:self.shutdown_request(request)
            return
        try:super().process_request(request,client_address)
        except BaseException:self.slots.release();raise
    def process_request_thread(self,request,client_address):
        try:super().process_request_thread(request,client_address)
        finally:self.slots.release()
    def handle_error(self,*args):pass


def serve(config):
    cfg=validate_config(config['hindsight_relay'])
    if not inspect_identity(cfg):raise SystemExit('relay_identity_unavailable')
    server=RelayServer(('127.0.0.1',cfg['listen_port']),make_handler(cfg))
    def stop(*_):threading.Thread(target=server.shutdown,daemon=True).start()
    for sig in (signal.SIGTERM,signal.SIGINT):signal.signal(sig,stop)
    try:server.serve_forever(poll_interval=.25)
    finally:server.server_close()
