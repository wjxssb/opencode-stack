"""Prepare ONLY a fresh attempt4 model namespace. Never starts any service/call.

Root owns gate configuration and launch authorization. Secret arguments are file
paths only; no credential is written to stdout, compose JSON, or public receipt.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import subprocess

BASE=Path(__file__).resolve().parent
ROOT=BASE.parents[2]
MODEL=BASE/'model'
TOKENIZER=Path('/home/frank/.local/share/engineering-memory/releases/1.0.0-rc7-631cb59ffd/tokenizers/qwen-native')
IMAGE='sha256:bf5159672a510f454761e4eecc5c06e13b4c1a7fff95360eafd9b4cd8165ca6e'
PG='pgvector/pgvector@sha256:cd4ccfdaf62cbfeb5c6ee19ef0dd663406d4ed740c320b324d016a90e85385b3'
NETWORK='engmem-attempt4-model'
NAMES=('engmem-attempt4-model-pg','engmem-attempt4-model-api')


def run(args):return subprocess.check_output(args,text=True).strip()


def prepare(gate_key_file,ledger_path,iterations):
    os.umask(0o077)
    assert run(['docker','image','inspect',IMAGE,'--format','{{.Id}}'])==IMAGE
    for name in NAMES:
        if run(['docker','ps','-aq','--filter','name=^/'+name+'$']):raise ValueError('candidate_name_exists')
    if run(['ss','-ltnH','( sport = :18906 or sport = :18908 )']):raise ValueError('candidate_port_occupied')
    ids=run(['docker','network','ls','-q']).split()
    for n in json.loads(run(['docker','network','inspect',*ids])) if ids else []:
        if n['Name']==NETWORK:raise ValueError('candidate_network_exists')
        for c in n.get('IPAM',{}).get('Config') or []:
            subnet=ipaddress.ip_network(c['Subnet']) if c.get('Subnet') else None
            if subnet is not None and subnet.version==4 and subnet.overlaps(ipaddress.ip_network('172.30.81.0/24')):raise ValueError('candidate_subnet_overlap')
    ledger_path=Path(ledger_path).absolute()
    if ledger_path.resolve()!=ledger_path:raise ValueError('noncanonical_ledger_path')
    ledger_path.relative_to(ROOT/'production/attempt4/model/private')
    if not ledger_path.is_file() or ledger_path.stat().st_uid!=1000:raise ValueError('root_must_prepare_shared_ledger_uid1000')
    gate_key_file=Path(gate_key_file).resolve()
    gate_key_file.relative_to(ROOT/'production/attempt4')
    if gate_key_file.stat().st_mode & 0o077:raise ValueError('gate_key_file_must_be_private')
    key=gate_key_file.read_text().strip()
    if not key or any(c in key for c in '\n\r='):raise ValueError('invalid_key_file')
    if MODEL.exists():raise ValueError('fresh_namespace_already_prepared')
    (MODEL/'private').mkdir(parents=True,mode=0o700)
    (MODEL/'data').mkdir(mode=0o700)
    def private(name,value):
        with (MODEL/'private'/name).open('x') as f:f.write(value)
    password,api_key=secrets.token_hex(32),secrets.token_hex(32)
    private('db.env',f'POSTGRES_USER=attempt4\nPOSTGRES_DB=attempt4\nPOSTGRES_PASSWORD={password}\n')
    private('api.token',api_key+'\n')
    private('api.env',f'HINDSIGHT_API_DATABASE_URL=postgresql://attempt4:{password}@db:5432/attempt4\nHINDSIGHT_API_TENANT_API_KEY={api_key}\nHINDSIGHT_API_LLM_API_KEY={key}\n')
    env={
      'ENGMEM_REQUIRE_JOBS':'true','ENGMEM_RETAIN_BUDGET_MODE':'job-gate-v1','ENGMEM_JOB_GATE_URL':'http://172.30.81.1:18908','ENGMEM_JOB_LEDGER_ROOT':'/job-state','ENGMEM_JOB_LEDGER_PATH':'/job-state/'+ledger_path.name,'ENGMEM_JOB_LEASE_SECONDS':'120',
      'HINDSIGHT_API_DATABASE_SCHEMA':'attempt4','HINDSIGHT_API_LLM_PROVIDER':'openai','HINDSIGHT_API_LLM_MODEL':'qwen3.8-flash-next','HINDSIGHT_API_LLM_BASE_URL':'http://172.30.81.1:18908/v1',
      'HINDSIGHT_API_LLM_MAX_RETRIES':'0','HINDSIGHT_API_LLM_MAX_CONCURRENT':'1','HINDSIGHT_API_LLM_TIMEOUT':'240','HINDSIGHT_API_LLM_CONNECT_TIMEOUT':'5','HINDSIGHT_API_LLM_TEMPERATURE':'0',
      'HINDSIGHT_API_WORKER_MAX_RETRIES':'0','HINDSIGHT_API_WORKER_MAX_SLOTS':'1','HINDSIGHT_API_WORKER_CONSOLIDATION_RESERVED_SLOTS':'0','HINDSIGHT_API_WORKER_ID':'engmem-attempt4-model-worker',
      'HINDSIGHT_API_ENABLE_AUTO_CONSOLIDATION':'false','HINDSIGHT_API_CONSOLIDATION_MAX_ATTEMPTS':'1','HINDSIGHT_API_MCP_ENABLED':'false',
      'HINDSIGHT_API_RETAIN_MAX_COMPLETION_TOKENS':'3200','HINDSIGHT_API_CONSOLIDATION_MAX_COMPLETION_TOKENS':'3200','HINDSIGHT_API_REFLECT_MAX_COMPLETION_TOKENS':'1600','HINDSIGHT_API_REFLECT_MAX_ITERATIONS':str(iterations),'ENGMEM_REFLECT_TOKENIZER_DIR':'/engmem/qwen-native','ENGMEM_REFLECT_TOKENIZER_SHA256':'{"Strata/tools/strata_tokenizer.py":"71faebb79f37253bef706c2ad87c91c655d1df14c5f3dc3184e130885c21df0f","tokenizer/merges.txt":"4ba698529766c7a2f5052083ea10cdf2485577f5237a332ee291054eb11e3332","tokenizer/token_type.json":"5088c8c298fc06af8382ddb3b76c888703ac2634e82263b97eedcc2ad202738b","tokenizer/vocab.json":"4ba64f0332abcfb0b600b7df1537d1e836e68009d5fb7cdb77339738dc6365c4"}','ENGMEM_REFLECT_METADATA_KEYS':'lane,outcome','HINDSIGHT_API_REFLECT_MAX_CONTEXT_TOKENS':'8690',
      'HINDSIGHT_API_RETAIN_CHUNK_SIZE':'26000','HINDSIGHT_API_RETAIN_STRUCTURED_CHUNK_SIZE':'26000','HINDSIGHT_API_RETAIN_MISSION':'Engineering memory for a coding agent. Exact identifiers are the value of a fact: when the text states a content hash or digest, a commit or revision ID, a file path, a symbol name, a port, an error or exit code, a version, or the result of a command that verified something, keep each one character-for-character inside the fact\'s "what" - full length, never shortened, truncated or paraphrased. A verified result (for example a file\'s sha256 printed by a command) is a fact of its own that names what was checked and the exact value. Cover the whole text: facts stated near the end matter as much as facts at the start. Text marked [REDACTED:...] stays redacted; never reconstruct it.','HINDSIGHT_API_RETAIN_MAX_CONCURRENT':'1','HINDSIGHT_API_RETAIN_STORE_MAX_CONCURRENT':'1','HINDSIGHT_API_RECALL_MAX_CONCURRENT':'1',
      'HINDSIGHT_API_DB_POOL_MIN_SIZE':'1','HINDSIGHT_API_DB_POOL_MAX_SIZE':'5','HINDSIGHT_API_READ_DB_POOL_MIN_SIZE':'1','HINDSIGHT_API_READ_DB_POOL_MAX_SIZE':'3',
      'HINDSIGHT_API_EMBEDDINGS_PROVIDER':'onnx','HINDSIGHT_API_EMBEDDINGS_ONNX_MODEL_PATH':'/models/onnx/model_quantized.onnx','HINDSIGHT_API_EMBEDDINGS_ONNX_TOKENIZER_NAME_OR_PATH':'/models','HINDSIGHT_API_EMBEDDINGS_ONNX_DIMENSIONS':'384','HINDSIGHT_API_EMBEDDINGS_ONNX_BATCH_SIZE':'1','HINDSIGHT_API_EMBEDDINGS_ONNX_DEVICE':'cpu','HINDSIGHT_API_EMBEDDINGS_ONNX_CPU_MEM_ARENA':'false','HINDSIGHT_API_RERANKER_PROVIDER':'rrf',
      'HINDSIGHT_API_TENANT_EXTENSION':'hindsight_api.extensions.builtin.tenant:ApiKeyTenantExtension','HINDSIGHT_API_OTEL_TRACES_ENABLED':'false','HINDSIGHT_API_METRICS_INCLUDE_BANK_ID':'false','HINDSIGHT_API_METRICS_INCLUDE_TENANT':'false','OTEL_SDK_DISABLED':'true','DO_NOT_TRACK':'1',
      'HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1','TOKENIZERS_PARALLELISM':'false','HF_HUB_DISABLE_TELEMETRY':'1','OMP_NUM_THREADS':'1','OPENBLAS_NUM_THREADS':'1','CUDA_VISIBLE_DEVICES':''}
    for stage in ('RETAIN','REFLECT','CONSOLIDATION','MENTAL_MODEL_REFRESH'):
        env['HINDSIGHT_API_'+stage+'_LLM_MAX_CONCURRENT']='1';env['HINDSIGHT_API_'+stage+'_LLM_MAX_RETRIES']='0'
    common={'restart':'no','security_opt':['no-new-privileges:true'],'networks':['isolated'],'labels':{'engmem.attempt':'attempt4-model','engmem.engine_commit':'fb11ddfeac4d5fe9e9ffd96ce144a5284ad7f5a5'},'logging':{'driver':'json-file','options':{'max-size':'3m','max-file':'2'}}}
    compose={'name':NETWORK,'services':{
      'db':{**common,'container_name':NAMES[0],'image':PG,'cpus':.5,'mem_limit':'384m','memswap_limit':'384m','pids_limit':128,'shm_size':'64m','env_file':['private/db.env'],'volumes':['./data/pg:/var/lib/postgresql/data'],'command':['postgres','-c','shared_buffers=64MB','-c','work_mem=4MB','-c','max_connections=30','-c','synchronous_commit=on'],'healthcheck':{'test':['CMD-SHELL','pg_isready -h 127.0.0.1 -U attempt4 -d attempt4'],'interval':'2s','timeout':'2s','retries':30}},
      'api':{**common,'container_name':NAMES[1],'image':IMAGE,'cpus':2,'mem_limit':'1536m','memswap_limit':'1536m','pids_limit':256,'user':'1000:1000','read_only':True,'cap_drop':['ALL'],'tmpfs':['/tmp:size=128m,mode=1777'],'env_file':['private/api.env'],'environment':env,'ports':['127.0.0.1:18906:8888'],'volumes':[str(ROOT/'deployment/hindsight/models/multilingual-e5-small')+':/models:ro',str(TOKENIZER)+':/engmem/qwen-native:ro',str(ledger_path.parent)+':/job-state'],'depends_on':{'db':{'condition':'service_healthy'}}}},
      'networks':{'isolated':{'name':NETWORK,'internal':True,'ipam':{'config':[{'subnet':'172.30.81.0/24','gateway':'172.30.81.1'}]}}}}
    (MODEL/'compose.json').write_text(json.dumps(compose,indent=2)+'\n')
    inode=ledger_path.stat()
    receipt={'status':'PREPARED_NOT_STARTED','at':datetime.now(timezone.utc).isoformat(),'image':IMAGE,'pg_image':PG,'service_instance':'engmem-attempt4-model','generation_calls':0,'shared_ledger':str(ledger_path),'ledger_device':inode.st_dev,'ledger_inode':inode.st_ino,'compose_sha256':hashlib.sha256((MODEL/'compose.json').read_bytes()).hexdigest(),'api_token_file':str(MODEL/'private/api.token'),'reflect_base_iterations':iterations,'scope':'ROOT_MUST_PROVIDE_NEW_EPOCH_BANK'}
    (MODEL/'prepared.json').write_text(json.dumps(receipt,indent=2)+'\n')
    print(json.dumps({'status':receipt['status'],'compose':str(MODEL/'compose.json'),'secrets_printed':False}))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--gate-key-file',required=True);p.add_argument('--ledger-path',required=True);p.add_argument('--iterations',type=int,choices=(4,6),default=6)
    a=p.parse_args();prepare(a.gate_key_file,a.ledger_path,a.iterations)
