"""One bounded snapshot for the TypeScript worker; shared Python policy."""
import json
import sys
from .snapshot import snapshot,digest,material,EXTENSIONS
from pathlib import Path

def main():
    req=json.loads(sys.stdin.readline(64000))
    try:
        manifest,texts=snapshot(req['root'],req.get('max_files',4000))
        result={'ok':True,**material(manifest),'manifest_hash':digest(manifest),
                'physical_files':sorted(texts),
                'logical_code_source_count':sum(Path(p).suffix in EXTENSIONS for p in manifest),
                'physical_code_source_count':sum(Path(p).suffix in EXTENSIONS for p in texts),
                'configuration_file_count':sum(Path(p).suffix not in EXTENSIONS for p in manifest),
                'qualified_symlink_count':sum(bool(e['link_hops']) for e in manifest.evidence.values()),
                'rejected_symlink_count':0}
    except Exception as exc:
        result={'ok':False,'error':str(exc)[:200]}
    print(json.dumps(result,separators=(',',':')),flush=True)

if __name__=='__main__':main()
