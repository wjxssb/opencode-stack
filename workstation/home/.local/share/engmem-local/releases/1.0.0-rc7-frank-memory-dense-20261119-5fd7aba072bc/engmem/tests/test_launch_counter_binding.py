"""The release launcher's counter-interpreter binding (production/attempt4/deployment/runtime_launch.py) for each gate
base: hosted (pinned tokenizer file), routed (no base backend, 2026-10-21: no GLM base), local (native counter)."""
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('runtime_launch', Path(__file__).resolve().parents[2] / 'production/attempt4/deployment/runtime_launch.py')
launch = importlib.util.module_from_spec(spec); spec.loader.exec_module(launch)
COUNTER = '/counter/bin/python'


class Binding(unittest.TestCase):
    def test_a_routed_base_needs_no_tokenizer(self):
        launch.check_counter_binding({'backend_kind': 'routed', 'selection': {'choices': {}}}, COUNTER)

    def test_hosted_and_routed_bases_never_name_a_native_counter(self):
        for kind in ('cloud-openai', 'routed'):
            with self.assertRaisesRegex(ValueError, 'counter_configuration_binding_changed'):
                launch.check_counter_binding({'backend_kind': kind, 'tokenizer': {'python': COUNTER}}, COUNTER)
        launch.check_counter_binding({'backend_kind': 'cloud-openai', 'tokenizer': {'path': 'glm.json'}}, COUNTER)

    def test_a_local_base_and_local_choices_use_the_reviewed_counter(self):
        launch.check_counter_binding({'backend_kind': 'local', 'tokenizer': {'python': COUNTER}}, COUNTER)
        for gate in ({'backend_kind': 'local', 'tokenizer': {'python': '/other'}}, {'backend_kind': 'local'},
                     {'backend_kind': 'routed', 'selection': {'choices': {'x/y': {'kind': 'local', 'tokenizer': {'python': '/other'}}}}}):
            with self.assertRaises(ValueError):
                launch.check_counter_binding(gate, COUNTER)


if __name__ == '__main__':
    unittest.main()
