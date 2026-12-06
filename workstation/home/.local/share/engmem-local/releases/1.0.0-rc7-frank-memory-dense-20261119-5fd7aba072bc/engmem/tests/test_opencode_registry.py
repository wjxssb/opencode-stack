import json
import tempfile
import unittest
from pathlib import Path

from engmem.sources.opencode import ExportError, OpenCodeAPI


class RegistryEndpoint(unittest.TestCase):
    def api(self, registration):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "service.json"
            path.write_text(json.dumps(registration))
            return OpenCodeAPI.from_registry(path)

    def test_managed_service_registration_url(self):
        api = self.api({"id": "gen", "version": "2.0.22", "url": "http://127.0.0.1:49374", "pid": 1, "password": "pw"})
        self.assertEqual(api.base, "http://127.0.0.1:49374")

    def test_legacy_hostname_port_registration(self):
        api = self.api({"hostname": "127.0.0.1", "port": 4096, "password": "pw"})
        self.assertEqual(api.base, "http://127.0.0.1:4096")

    def test_rejects_non_loopback_or_incomplete_url(self):
        for url in ("http://10.0.0.5:49374", "https://127.0.0.1:49374", "http://127.0.0.1", "http://127.0.0.1:49374/api"):
            with self.subTest(url=url), self.assertRaises(ExportError):
                self.api({"url": url, "password": "pw"})

    def test_rejects_ambiguous_endpoint(self):
        with self.assertRaises(ExportError):
            self.api({"url": "http://127.0.0.1:49374", "port": 4096, "password": "pw"})


if __name__ == "__main__":
    unittest.main()
