"""Small loopback relay to an exact pinned private Tencent Skill facade."""
import http.client,http.server,json,socket,threading
from engmem.relay import inspect_identity

ALLOWED={'/v3/skill/create','/v3/skill/get','/v3/skill/get-by-name','/v3/skill/files/read'}

class RegistryRelay:
    def __init__(self,identity,port=0):
        slots=threading.BoundedSemaphore(4)
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                upstream=None;upstream_socket=None;expired=threading.Event();response=None
                def expire():
                    expired.set()
                    for sock in (self.connection,upstream_socket):
                        if sock:
                            try:sock.shutdown(socket.SHUT_RDWR)
                            except OSError:pass
                def reply(status,value):
                    body=value if isinstance(value,bytes) else json.dumps(value).encode()
                    self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)));self.send_header('Connection','close');self.end_headers();self.wfile.write(body)
                if not slots.acquire(blocking=False):reply(503,{'code':50301});return
                timer=threading.Timer(2,expire);timer.daemon=True;timer.start()
                try:
                    self.connection.settimeout(2)
                    if self.path not in ALLOWED:reply(404,{'code':40401});return
                    if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length',[]))!=1 or any(len(self.headers.get_all(k,[]))!=1 for k in ('Authorization','x-tdai-service-id')):
                        reply(400,{'code':40001});return
                    n=int(self.headers['Content-Length'])
                    if not 0<n<=128000:reply(413,{'code':41301});return
                    if not inspect_identity(identity):reply(503,{'code':50302});return
                    raw=self.rfile.read(n)
                    if len(raw)!=n:raise ValueError('incomplete body')
                    upstream=http.client.HTTPConnection(identity['target_ip'],8421,timeout=2)
                    upstream.connect();upstream_socket=upstream.sock
                    if expired.is_set():raise ValueError('absolute relay deadline')
                    upstream.request('POST',self.path,raw,{k:self.headers[k] for k in ('Authorization','x-tdai-service-id')}|{'Content-Type':'application/json'})
                    response=upstream.getresponse();body=response.read(192001)
                    if expired.is_set() or len(body)>192000 or not inspect_identity(identity):raise ValueError('bounded identity readback failed')
                    reply(response.status,body)
                except (OSError,ValueError,http.client.HTTPException):
                    try:reply(502,{'code':50201})
                    except OSError:pass
                finally:
                    timer.cancel()
                    if response:response.close()
                    if upstream:upstream.close()
                    slots.release()
        self.server=http.server.ThreadingHTTPServer(('127.0.0.1',port),H);self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.port=self.server.server_address[1]
    def close(self):self.server.shutdown();self.server.server_close();self.thread.join(3)

if __name__=='__main__':
    import argparse,signal
    from pathlib import Path
    parser=argparse.ArgumentParser();parser.add_argument('--config',required=True);a=parser.parse_args()
    cfg=json.loads(Path(a.config).read_text());relay=RegistryRelay(cfg['identity'],cfg['listen_port']);stopped=threading.Event()
    for s in (signal.SIGINT,signal.SIGTERM):signal.signal(s,lambda *_:stopped.set())
    stopped.wait();relay.close()
