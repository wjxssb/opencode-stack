"""One fixed durable extraction job binding for vendor SDK transports.

The gate owns native token counting, one-use dispatch and usage settlement.
Vendor retries reuse this same binding; they cannot create/reset a job budget.
"""
from __future__ import annotations
import http.client
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import hmac
import ipaddress
import json
import threading
import time
from urllib.parse import urlsplit
from ..job_budget import JobStopped,payload_hash

class TransportError(RuntimeError):pass
class Waiting(RuntimeError):pass

class JobTransport:
    def __init__(self,ledger,job_id,round_id,fence,gate_url,bearer,*,timeout=65):
        u=urlsplit(gate_url)
        try:address=ipaddress.ip_address(u.hostname)
        except ValueError:raise ValueError('explicit_local_gate_ip_required') from None
        if u.scheme!='http' or not (address.is_loopback or address.is_private) or address.is_unspecified or address.is_multicast or address.is_reserved or not u.port or u.path not in ('','/v1') or u.query or u.fragment or u.username or u.password:
            raise ValueError('explicit_local_gate_origin_required')
        if not bearer or not fence or not 0<float(timeout)<=240:raise ValueError('invalid_fixed_job_transport')
        self.ledger,self.job_id,self.round_id,self.fence=ledger,job_id,round_id,fence
        self.host,self.port,self.bearer,self.timeout=u.hostname,u.port,bearer,float(timeout)
        self._checkpoint()

    def _checkpoint(self):
        self.ledger.checkpoint(self.job_id)
        job=self.ledger.get(self.job_id)
        rounds=[r for r in job['round_records'] if r['round_id']==self.round_id]
        if len(rounds)!=1 or rounds[0]['status']!='RUNNING' or rounds[0]['fence']!=self.fence:
            raise ValueError('fixed_job_round_binding_mismatch')
        if rounds[0]['lease_until']<=time.time():
            # Preserve the ledger's fenced lease transition; never start a new round.
            self.ledger.heartbeat(self.job_id,self.round_id,self.fence)
        return min(self.timeout,job['spec']['limits']['deadline']-time.time())

    def _request(self,path,body,headers=None):
        timeout=min(self._checkpoint(),20) if path=='/internal/job/reserve' else self._checkpoint()
        if timeout<=0:raise TransportError('job_deadline_exhausted')
        raw=json.dumps(body,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
        if len(raw)>4*1024*1024:raise ValueError('extractor_payload_bound_exceeded')
        conn=http.client.HTTPConnection(self.host,self.port,timeout=timeout)
        try:
            conn.request('POST',path,raw,{'Content-Type':'application/json','Authorization':'Bearer '+self.bearer,**(headers or {})})
            response=conn.getresponse();data=response.read(4*1024*1024+1)
            if len(data)>4*1024*1024:raise TransportError('gate_response_bound_exceeded')
            answer=json.loads(data)
            if response.status!=200:
                status=answer.get('job_status') if isinstance(answer,dict) else None
                if status:raise JobStopped(self.job_id,status,'gate_rejected_job')
                if path=='/v1/chat/completions' and response.status==503 and isinstance(answer,dict) and answer.get('error') in ('single_flight','shared_model_busy_or_identity_unknown'):
                    reservation_id=(headers or {}).get('X-Engmem-Reservation-ID')
                    job=self.ledger.get(self.job_id)
                    same=[c for c in job['call_records'] if c['reservation_id']==reservation_id and c['round_id']==self.round_id]
                    if job['status']=='ACTIVE' and len(same)==1 and same[0]['status']=='RESERVED' and same[0]['request_hash']==payload_hash(body):
                        raise Waiting('known_busy_before_dispatch')
                raise TransportError('gate_rejected_request_'+str(response.status))
            if not isinstance(answer,dict):raise TransportError('gate_response_not_object')
            return answer
        finally:conn.close()

    def _stop_unknown(self,reason):
        # Reserve or dispatch response loss may have persisted a call. Charge it
        # conservatively; a settled but lost result still stops the logical job.
        job=self.ledger.get(self.job_id)
        outstanding=[c for c in job['call_records'] if c['round_id']==self.round_id and c['status'] in ('RESERVED','DISPATCHED')]
        for call in outstanding:
            try:self.ledger.unknown(self.job_id,call['reservation_id'],reason)
            except JobStopped:pass
        if not outstanding:self.ledger.fail(self.job_id,reason)

    def prepare(self,payload):
        try:
            grant=self._request('/internal/job/reserve',{'job_id':self.job_id,'round_id':self.round_id,'fence':self.fence,'payload':payload})
            if not isinstance(grant.get('payload'),dict) or grant.get('request_hash')!=payload_hash(grant['payload']) or not grant.get('reservation_id'):
                raise TransportError('invalid_native_gate_grant')
            return grant
        except JobStopped:raise
        except Exception:
            self._stop_unknown('extractor_reserve_response_unknown')
            raise TransportError('extractor_reserve_failed_no_retry') from None

    def dispatch(self,grant):
        if not isinstance(grant,dict) or not isinstance(grant.get('payload'),dict) or grant.get('request_hash')!=payload_hash(grant['payload']):
            raise ValueError('normalized_grant_changed')
        try:
            while True:
                try:
                    return self._request('/v1/chat/completions',grant['payload'],{'X-Engmem-Job-ID':self.job_id,
                        'X-Engmem-Reservation-ID':grant['reservation_id']})
                except Waiting:
                    # Exact known non-dispatch: wait inside the original deadline
                    # and reuse this reservation. A timeout/UNKNOWN never retries.
                    time.sleep(min(.25,max(.001,self._checkpoint())))
        except JobStopped:raise
        except Exception:
            self._stop_unknown('extractor_dispatch_response_unknown')
            raise TransportError('extractor_dispatch_failed_no_retry') from None

    def complete(self,payload):return self.dispatch(self.prepare(payload))

    def heartbeat(self,stop):
        """Worker owns this bounded thread; caller sets stop and joins on exit."""
        while not stop.wait(5):
            try:self.ledger.heartbeat(self.job_id,self.round_id,self.fence)
            except (JobStopped,ValueError):return


class JobProxy:
    """Private OpenAI wire adapter for SDKs lacking per-dispatch job hooks.

    One proxy binds one existing job/round. It has no job-creation API or generic
    forwarder. Credential and host/network binding belong to the candidate owner.
    """
    def __init__(self,transport,host,bearer,*,port=0):
        try:address=ipaddress.ip_address(host)
        except ValueError:raise ValueError('explicit_private_proxy_ip_required') from None
        if not (address.is_loopback or address.is_private) or address.is_unspecified or address.is_multicast or address.is_reserved or not bearer:raise ValueError('private_proxy_binding_required')
        self.transport,self.bearer=transport,bearer
        self.stop=threading.Event();self.lock=threading.Lock();owner=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def setup(self):
                super().setup();self.connection.settimeout(5)
            def reply(self,status,value):
                raw=json.dumps(value,ensure_ascii=False,separators=(',',':')).encode()
                self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            def do_POST(self):
                if self.path!='/v1/chat/completions' or not hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+owner.bearer):
                    self.reply(403,{'error':{'message':'fixed extraction proxy authorization required','type':'permission_error'}});return
                if not owner.lock.acquire(blocking=False):
                    self.reply(429,{'error':{'message':'fixed extraction job busy','type':'rate_limit_error'}});return
                try:
                    n=int(self.headers.get('Content-Length','0'))
                    if not 0<n<=4*1024*1024:raise ValueError('payload_limit')
                    payload=json.loads(self.rfile.read(n))
                    if not isinstance(payload,dict):raise ValueError('payload_object_required')
                    self.reply(200,owner.transport.complete(payload))
                except JobStopped as exc:self.reply(429,{'error':{'message':'fixed extraction job stopped','type':'rate_limit_error'},'job_status':exc.status})
                except TransportError:self.reply(503,{'error':{'message':'fixed extraction outcome unavailable; continuation stopped','type':'server_error'}})
                except (ValueError,TimeoutError):self.reply(400,{'error':{'message':'invalid bounded extraction request','type':'invalid_request_error'}})
                finally:owner.lock.release()
        self.server=ThreadingHTTPServer((host,port),Handler);self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.lease=threading.Thread(target=transport.heartbeat,args=(self.stop,),daemon=True)
    @property
    def port(self):return self.server.server_port
    def start(self):self.thread.start();self.lease.start();return self
    def close(self):
        self.stop.set();self.server.shutdown();self.server.server_close();self.thread.join(2);self.lease.join(2)
