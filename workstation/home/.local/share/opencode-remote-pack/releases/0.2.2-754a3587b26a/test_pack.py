"""opencode-remote-pack: what goes into a pack and how its host side installs, checks and rolls back (hermetic)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pack  # noqa: E402
import host  # noqa: E402


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        rel = self.home / ".local/share/opencode-document/releases/0.1.0-abc/plugin"
        rel.mkdir(parents=True)
        (rel / "package.json").write_text('{"name":"doc"}')
        (rel / "index.js").write_text("export default {}")
        k = self.home / ".local/share/opencode-plugins/kernel/drv-1"
        k.mkdir(parents=True)
        (k / "package.json").write_text('{"name":"k"}')
        self.blender = self.home / ".local/share/opencode-blender/releases/1.0-x/plugin"
        self.blender.mkdir(parents=True)
        (self.home / ".local/state/cwk").mkdir(parents=True)
        self.cfg = {"plugins": [
            {"package": str(rel)},
            {"package": str(k), "options": {"socket": str(self.home / ".local/state/cwk/kernel.sock")}},
            {"package": str(self.blender)},
            {"package": str(self.home / ".local/share/opencode-plugins/trace/x")},
        ], "mcp": {"servers": {"web": {"command": ["x"]}}}}
        self.cfgfile = Path(self.tmp.name) / "opencode.jsonc"
        self.cfgfile.write_text("// a comment\n" + json.dumps(self.cfg, indent=1).replace("}\n", "},\n", 0))

    def tearDown(self):
        self.tmp.cleanup()


class Plan(Fixture):
    def test_only_class_b_plugins_go_and_state_is_the_hosts_own(self):
        items = pack.plan(self.cfg, self.home)
        self.assertEqual([i["name"] for i in items], ["document", "kernel"])
        kernel = items[1]
        self.assertEqual(kernel["config"]["options"]["socket"], "${HOME}/.local/state/cwk/kernel.sock")
        self.assertIn({"kind": "socket", "path": "${HOME}/.local/state/cwk/kernel.sock", "what": "the service kernel.sock of kernel"},
                      kernel["needs"])
        self.assertTrue(items[0]["config"]["package"].startswith("${PACK}/home/.local/share/opencode-document/releases/0.1.0-abc"))

    def test_a_credential_in_the_options_stops_the_build(self):
        self.cfg["plugins"][1]["options"]["apiToken"] = "sk-123"
        with self.assertRaises(pack.Refused) as caught:
            pack.plan(self.cfg, self.home)
        self.assertEqual(caught.exception.code, "SECRET_IN_OPTIONS")

    def test_jsonc_comments_and_trailing_commas(self):
        f = Path(self.tmp.name) / "c.jsonc"
        f.write_text('{\n // note "x"\n "a": "http://x//y", /* block */ "b": [1, 2,],\n}\n')
        self.assertEqual(pack.load_jsonc(f), {"a": "http://x//y", "b": [1, 2]})


class HostSide(Fixture):
    def build(self, cfg=None):
        f = Path(self.tmp.name) / f"cfg{len(list(Path(self.tmp.name).glob('cfg*')))}.json"
        f.write_text(json.dumps(cfg or self.cfg))
        return pack.build(f, Path(self.tmp.name) / "out", self.home)

    def test_install_verify_doctor_rollback(self):
        root = Path(self.tmp.name) / "root"
        first = self.build()
        self.assertEqual(host.install(root, first["tarball"])["pack"], first["pack"])
        doc = host.doctor(root, self.home)
        self.assertEqual([r["name"] for r in doc["ready"]], ["document"])
        self.assertEqual(doc["unavailable"][0]["name"], "kernel")
        self.assertEqual(len(doc["runtimeConfig"]["plugins"]), 1)
        self.assertTrue(doc["runtimeConfig"]["plugins"][0]["package"].startswith(str(root / "packs/current/home")))
        cfg2 = dict(self.cfg, plugins=self.cfg["plugins"][:1])
        second = self.build(cfg2)
        self.assertNotEqual(first["pack"], second["pack"])
        self.assertEqual(host.install(root, second["tarball"])["previous"], first["pack"])
        self.assertEqual(host.rollback(root)["pack"], first["pack"])
        self.assertEqual(host.current(root), first["pack"])

    def test_a_damaged_pack_is_refused(self):
        root = Path(self.tmp.name) / "root"
        built = self.build()
        target = Path(built["dir"]) / "home/.local/share/opencode-document/releases/0.1.0-abc/plugin/index.js"
        target.write_text("tampered")
        import tarfile
        damaged = Path(self.tmp.name) / "damaged.tar.gz"
        with tarfile.open(damaged, "w:gz") as tf:
            tf.add(built["dir"], arcname=built["pack"])
        with self.assertRaises(host.Refused) as caught:
            host.install(root, damaged)
        self.assertEqual(caught.exception.code, "PACK_DAMAGED")
        self.assertIsNone(host.current(root))


if __name__ == "__main__":
    unittest.main()


class FullMode(unittest.TestCase):
    """The full-mode profile: pinned to this machine's identity, model relay as a reverse forward, written with a backup."""
    def setUp(self):
        import full
        self.full = full
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_profile_pins_identity_and_relays_the_local_model(self):
        expected = {"executableSha256": "a" * 64, "releaseDigest": "b" * 64, "database": "/home/frank/.local/share/opencode/opencode.db",
                    "plugins": ["opencode-goal"], "mcp": ["web"]}
        p = self.full.profile("box", "-p 2222 alice@10.0.0.5", expected=expected)
        self.assertEqual(p["expected"]["executableSha256"], "a" * 64)
        self.assertEqual(p["expected"]["plugins"], ["opencode-goal"])
        self.assertEqual(p["reverse"], [{"remote": port, "local": port} for port in self.full.local_model_ports()])
        self.assertIn(18080, self.full.local_model_ports())   # the gateway in front of Bonsai, as opencode.jsonc names it
        self.assertEqual(p["registration"], "~/.local/state/opencode/service.json")
        self.assertNotIn("reverse", self.full.profile("box", "h", model_relay=False, expected=expected))

    def test_write_profile_keeps_the_others_the_mode_and_a_backup(self):
        path = Path(self.tmp.name) / "ssh.json"
        path.write_text(json.dumps({"schema": "opencode.ssh.profiles.v1", "profiles": {"other": {"target": "x"}}}))
        os.chmod(path, 0o640)
        out = self.full.write_profile("box", {"target": "y"}, path=path)
        doc = json.loads(path.read_text())
        self.assertEqual(set(doc["profiles"]), {"other", "box"})
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertTrue(Path(out["backup"]).exists())
