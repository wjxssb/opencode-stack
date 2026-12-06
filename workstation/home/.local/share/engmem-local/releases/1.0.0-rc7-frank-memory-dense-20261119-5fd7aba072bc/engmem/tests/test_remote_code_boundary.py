"""Remote memory banks cannot fall back to the local current-code provider."""
import unittest
from unittest.mock import patch

from engmem.code import provider


class RemoteCodeBoundaryTests(unittest.TestCase):
    def test_remote_owner_presence_refuses_before_any_local_source_or_worker_access(self):
        # Both well-formed and malformed remote configuration must fail closed.
        # A configured epoch cannot turn a local code adapter into a remote one.
        for remote in ({"identity": {"owner_id": "owner_" + "a" * 64}}, {}, None):
            with self.subTest(remote=remote), \
                    patch.object(provider, "roots_for", side_effect=AssertionError("local roots inspected")) as roots, \
                    patch.object(provider, "git", side_effect=AssertionError("local git inspected")) as git, \
                    patch.object(provider, "TSServer", side_effect=AssertionError("local worker created")) as worker, \
                    patch.object(provider, "Path", side_effect=AssertionError("local path inspected")) as path:
                with self.assertRaisesRegex(ValueError, "remote_code_source_adapter_required"):
                    provider.CodeProvider({"opencode": {"remote_owner": remote},
                        "trusted_memory_epoch": {"mode": "QUALIFICATION"}, "code": {"enabled": True}})
                roots.assert_not_called(); git.assert_not_called(); worker.assert_not_called(); path.assert_not_called()

    def test_local_disabled_provider_retains_original_empty_context_behavior(self):
        with patch.object(provider, "roots_for", side_effect=AssertionError("disabled source inspected")) as roots:
            code = provider.CodeProvider({"account_id": "fixture", "opencode": {}, "code": {"enabled": False}})
            try:
                self.assertEqual(code.context("/fixture/local-project", "functionCall()"), [])
                self.assertEqual(code.status()["disabled"], 1)
                roots.assert_not_called()
            finally:
                code.close()


if __name__ == "__main__": unittest.main()
