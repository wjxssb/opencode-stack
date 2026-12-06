"""Operator-pinned helper entry; executes the existing code analyzer on its owner."""
from __future__ import annotations
import json
from pathlib import Path
import sys

# Python -I -S ignores user/site imports. All helper and parser bytes are bundled
# and SHA-checked by the native owner before and after this fixed invocation.
ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/'vendor')]

from engmem.code import provider


def main():
    raw=sys.stdin.buffer.read(32769)
    if len(raw)>32768:raise ValueError('code_request_limit')
    value=json.loads(raw)
    provider.TS_MODULE=value['typescript']
    code=provider.CodeProvider({'account_id':value['scope']['account_id'],'opencode':{},
        'state_dir':value['state_dir'],'code':{'enabled':True,'max_files':10000,'allowed_roots':[]}})
    try:
        rows=code.context(value['directory'],value['query'],limit=value['limit'],
            budget_s=value['budget_ms']/1000,scope=value['scope'])
        sys.stdout.write(json.dumps({'schema':'opencode-owner-code-result/v1','rows':rows},
            separators=(',',':'),ensure_ascii=False))
    finally:code.close()


if __name__=='__main__':main()
