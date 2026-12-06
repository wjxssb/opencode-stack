"""One Python analysis per process; stdin/stdout JSON, no listeners or disk writes."""
import json
import sys
import os
import hashlib
from pathlib import Path
from .pygraph import PyGraph

def main():
    req=json.loads(sys.stdin.readline(64000))
    try:
        graph=PyGraph(req['root'],req.get('max_files',4000))
        try:result=graph.context(req['name'],req.get('to'),req.get('depth',2),req.get('limit',2))
        finally:graph.close()
    except Exception as exc:
        reason=str(exc)
        result={'ok':False,'error':reason if reason.startswith('source_') else type(exc).__name__}
    result['worker_identity']={'pid':os.getpid(),'executable':sys.executable,'python_version':sys.version.split()[0],
        'source_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    print(json.dumps({'id':req.get('id'),**result},ensure_ascii=False),flush=True)

if __name__=='__main__':main()
