"""Export already pinned candidate images as ordinary immutable-release inputs."""
import hashlib,json,os,subprocess,time
from pathlib import Path

BASE=Path(__file__).resolve().parent
PINS={'hindsight':'sha256:bf5159672a510f454761e4eecc5c06e13b4c1a7fff95360eafd9b4cd8165ca6e',
      'pg':'sha256:cd4ccfdaf62cbfeb5c6ee19ef0dd663406d4ed740c320b324d016a90e85385b3',
      'tencent_registry':'sha256:b59a4a680f859d6a8f6d469ba8014b03a4489e137c0d15afc0d97210123e6b30'}

def sha(p):
    h=hashlib.sha256()
    with p.open('rb') as f:
        for block in iter(lambda:f.read(1<<20),b''):h.update(block)
    return h.hexdigest()

def main():
    os.umask(0o077);out=BASE/'artifacts/private'/('oci-'+str(time.time_ns()));out.mkdir(mode=0o700,parents=True)
    report={'kind':'PINNED_OCI_EXPORT_NO_BUILD','model_calls':0,'artifacts':{}}
    for name,pin in PINS.items():
        identity=subprocess.check_output(['docker','image','inspect',pin,'--format','{{.Id}}'],text=True).strip()
        if identity!=pin:raise ValueError('image_identity_mismatch')
        path=out/(name+'.tar')
        with path.open('xb') as f:
            result=subprocess.run(['docker','image','save',pin],stdout=f,stderr=subprocess.PIPE,timeout=180)
            f.flush();os.fsync(f.fileno())
        if result.returncode:raise RuntimeError('pinned_image_export_failed')
        if subprocess.check_output(['docker','image','inspect',pin,'--format','{{.Id}}'],text=True).strip()!=identity:
            raise ValueError('image_identity_changed')
        report['artifacts'][name]={'source':str(path),'sha256':sha(path),'bytes':path.stat().st_size,'image_sha256':identity}
        print(json.dumps({'exported':name,'bytes':path.stat().st_size}),flush=True)
    report['status']='PASS_PINNED_IMAGE_EXPORT'
    receipt=BASE/'artifacts'/('oci-exports-'+out.name.removeprefix('oci-')+'.json')
    with receipt.open('x') as f:json.dump(report,f,indent=2)
    print(json.dumps({'status':report['status'],'receipt':str(receipt)}),flush=True)

if __name__=='__main__':main()
