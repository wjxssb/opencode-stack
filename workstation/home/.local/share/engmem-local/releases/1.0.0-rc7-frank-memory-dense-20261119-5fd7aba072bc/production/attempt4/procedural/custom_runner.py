"""One proposal plus at most one schema repair; same immutable source packet."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from urllib.request import Request, build_opener, ProxyHandler

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[2]
sys.path.insert(0, str(ROOT))
from engmem.skills.ledger import validate_document


def parse(text):
    values = [text.strip()] + re.findall(r"```(?:json)?\s*(.*?)```", text, re.S)
    for value in values:
        try:
            obj = json.loads(value)
            if isinstance(obj, dict) and "steps" in obj:
                return obj
        except ValueError:
            pass
    raise ValueError("no complete proposal JSON")


def validate(proposal, packet, extractor):
    from engmem.skills.packet import validate_proposal
    environment=proposal.get('environment') if isinstance(proposal,dict) else None
    if not isinstance(environment,dict) or set(environment)!={'database_type','scope','transaction'}:
        raise ValueError('environment must contain only database_type, scope and transaction metadata; no credential field names')
    sop = validate_proposal(proposal,packet,extractor)
    required=("inspect_schema","begin_transaction","apply_candidate_migration","rollback_on_error","verify_restored_schema","close_database")
    if tuple(step.get("op") for step in sop["steps"])!=required:
        raise ValueError("proposal does not match the observed bounded SQLite procedure")
    return sop


def main():
    p=argparse.ArgumentParser()
    p.add_argument("run_dir")
    p.add_argument("--gate-url",required=True)
    p.add_argument("--key-file",required=True)
    a=p.parse_args()
    root=Path(a.run_dir).resolve()
    out=root/"custom"
    out.mkdir(exist_ok=False)
    raw=(root/"shared-episodes.json").read_text()
    packet=json.loads(raw)
    key=Path(a.key_file).read_text().strip()
    messages=[{"role":"system","content":(BASE/"extractor-contract.txt").read_text()+"\nReturn only the requested JSON object. No lifecycle fields."},
              {"role":"user","content":raw}]
    result={"extractor":"custom-attempt4/1","packet_sha256":hashlib.sha256(raw.encode()).hexdigest(),"transport_attempts":0,"status":"FAIL"}
    opener=build_opener(ProxyHandler({}))
    for attempt in range(2):
        body={"model":"qwen3.8-flash-next","messages":messages,"max_tokens":3200,"temperature":0,"stream":False,
              "chat_template_kwargs":{"enable_thinking":False},"response_format":{"type":"json_object"}}
        (out/f"request-{attempt+1}.json").write_text(json.dumps(body,ensure_ascii=False,indent=2))
        result["transport_attempts"]+=1
        start=time.monotonic()
        request=Request(a.gate_url+"/chat/completions",json.dumps(body).encode(),{"Content-Type":"application/json","Authorization":"Bearer "+key},method="POST")
        try:
            with opener.open(request,timeout=240) as response:
                answer=json.load(response)
            (out/f"response-{attempt+1}.json").write_text(json.dumps(answer,ensure_ascii=False,indent=2))
            text=answer["choices"][0]["message"]["content"]
            proposal=validate(parse(text),packet,"custom")
            (out/"proposal.json").write_text(json.dumps(proposal,ensure_ascii=False,indent=2))
            result.update(status="EXTRACTED_DRAFT",usage=answer.get("usage"),latency_ms=round((time.monotonic()-start)*1000,2))
            break
        except Exception as error:
            result.update(error_type=type(error).__name__,error_message=str(error)[:500])
            if attempt == 0 and "text" in locals():
                messages.extend([{"role":"assistant","content":text},{"role":"user","content":"Schema validation failed: "+str(error)[:300]+". Correct only the schema/provenance. Return full JSON; no new facts."}])
            else:
                break
    (out/"extract-result.json").write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    main()
