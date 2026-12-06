"""Verify the concrete independently deployable package dependency closure."""
import json
from pathlib import Path
import unittest
import release_plan


class RuntimeInventoryTests(unittest.TestCase):
    def test_latest_owner_and_lifecycle_have_all_runtime_files(self):
        root=release_plan.ROOT
        binding=root/'production/attempt4/owner/evidence/source-binding-latest-0bfed-final-3f760-20261008.json'
        supervisor=root/'production/attempt4/deployment/supervisor-package'
        if not binding.is_file() or not supervisor.is_dir():
            self.skipTest('real latest qualified artifact/package not supplied')
        oci=max((root/'production/attempt4/artifacts').glob('oci-exports-*.json'),key=lambda p:p.stat().st_mtime)
        result=release_plan.plan(root,oci,root/'production/attempt4/deployment/templates',[],
                                 owner_binding=binding,supervisor_package=supervisor)
        self.assertEqual(result['unresolved_inventory'],[])
        packages={p['target']:p for p in result['packages']}
        for name in ('owner_handoff.mjs','sdk-pin.json'):
            target='production/attempt4/deployment/'+name
            self.assertIn(target,packages)
            self.assertEqual(packages[target]['sha256'],release_plan.sha(root/target))
        for name in ('host-discovery.test.mjs','owner-ordinary-pty.test.mjs'):
            self.assertIn('production/attempt4/deployment/supervisor-qualification/'+name,packages)
        self.assertEqual(packages['adapter/server.mjs']['role'],
                         'legacy_component_test_support_not_production_plugin')
        selected=json.loads(binding.read_text())
        self.assertEqual(packages['owner/bin/opencode']['sha256'],selected['binary_sha256'])
        self.assertEqual(packages['owner/owner-helper.js']['sha256'],selected['helper_sha256'])
        for name,h in selected['latest_upstream_capability_files'].items():
            self.assertEqual(packages['owner/source/'+name]['sha256'],h)
        for name in ('server.js','src/host-discovery.js','release-manifest.json',
                     'node_modules/@opencode/client/dist/promise/service.js'):
            self.assertIn('plugins/supervisor/'+name,packages)
        self.assertTrue(all(Path(p['source']).is_file() and not Path(p['source']).is_symlink()
                            for p in packages.values()))
        for target in ('plugins/supervisor/node_modules/.bin/node-gyp-build-optional-packages',
                       'dependencies/node/typescript/bin/tsc',
                       'dependencies/node/typescript/bin/tsserver'):
            self.assertTrue(packages[target]['executable'], target)


if __name__=='__main__':unittest.main()
