import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

BASE=Path(__file__).resolve().parent;sys.path.insert(0,str(BASE))
SPEC=importlib.util.spec_from_file_location('owned_units',BASE/'render_units.py')
TOOL=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(TOOL)


class OwnedUnitBindingTests(unittest.TestCase):
    def test_all_backends_relays_and_complete_backup_bound_without_lifecycle_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);release=root/'release';release.mkdir();files={}
            for name in ['production/attempt4/deployment/container_service.py','production/tools/registry_relay.py','production/tools/full_snapshot.py','production/attempt4/deployment/runtime_launch.py','production/tools/release.py','dependencies/python-runtime-inventory.json','dependencies/node/typescript/package.json','dependencies/node/typescript/lib/typescript.js']:
                p=release/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('qualified artifact fixture');files[name]=TOOL.C.sha(p)
            manifest=release/'MANIFEST.json';manifest.write_text(json.dumps({'version':'1.0.0-rc7-test','files':files}))
            cfg=root/'config.json';full=root/'full-recovery.json';relay=root/'registry-relay.json'
            for p in [cfg,full,relay]:p.write_text('{}')
            descriptors={}
            for kind in TOOL.C.KINDS:
                p=root/(kind+'.json');p.write_text(json.dumps({'kind':kind}));descriptors[kind]={'path':str(p),'sha256':TOOL.C.sha(p)}
            interpreter=Path(sys.executable).resolve()
            spec={'release':str(release),'artifact_manifest_sha256':TOOL.C.sha(manifest),'python':str(interpreter),'python_sha256':TOOL.C.sha(interpreter),
                'counter_python':str(interpreter),'config':str(cfg),'gate_config':str(full),'full_recovery_config':str(full),'registry_relay_config':str(relay),'descriptors':descriptors}
            units=TOOL.render(spec)
            self.assertIn('engineering-memory-postgres.service',units);self.assertIn('engineering-memory-tencent-registry.service',units)
            self.assertIn('engineering-memory-hindsight-relay.service',units);self.assertIn('engineering-memory-tencent-relay.service',units)
            self.assertIn('Environment=ENGMEM_CONFIG='+str(full),units['engineering-memory-backup.service'])
            self.assertIn('--config '+str(full)+' gate',units['engineering-memory-llm-gate.service'])
            for name in ('llm-gate','hindsight-relay','capture','deliver','bridge','backup'):
                text=units['engineering-memory-'+name+'.service']
                self.assertIn('-I -S -B '+str(release)+'/production/attempt4/deployment/runtime_launch.py',text)
                self.assertIn('--manifest-sha256 '+spec['artifact_manifest_sha256'],text)
                self.assertIn('--counter-python '+str(interpreter),text)
                self.assertNotIn('-m engmem.',text)
            self.assertIn('MemoryMax=3072M',units['engineering-memory-bridge.service'])
            self.assertIn('MemoryMax=512M',units['engineering-memory-llm-gate.service'])
            api=units['engineering-memory-hindsight.service']
            self.assertIn('Wants=engineering-memory-llm-gate.service',api);self.assertIn('Requires=engineering-memory-postgres.service\n',api)
            self.assertNotIn('Requires=engineering-memory-postgres.service engineering-memory-llm-gate.service',api)
            self.assertNotIn('Requires=engineering-memory-hindsight.service',units['engineering-memory-llm-gate.service'])
            graph={name:[] for name in units}
            for name,text in units.items():
                self.assertNotIn('compose',text);self.assertNotIn('/current',text);self.assertNotIn('/bin/sh',text)
                for line in text.splitlines():
                    if line.startswith(('After=','Requires=')):graph[name].extend(n for n in line.split('=',1)[1].split() if n in graph)
            def visit(node,stack):
                self.assertNotIn(node,stack,'owned backend lifecycle dependency cycle')
                for next_node in graph[node]:visit(next_node,stack+[node])
            for node in graph:visit(node,[])
            spec['descriptors']['hindsight-api']['sha256']='0'*64
            with self.assertRaisesRegex(ValueError,'descriptor'):TOOL.render(spec)


if __name__=='__main__':unittest.main()
