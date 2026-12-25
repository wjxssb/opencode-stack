import unittest
from types import SimpleNamespace
from unittest.mock import patch

import coordinate_mapping
import private_layout


class LayoutError(Exception):
    pass


class PrivateLayout(unittest.TestCase):
    def setUp(self):
        self.server = SimpleNamespace(HOST_DISPLAY="", ToolError=LayoutError)
        self.left = {"x": 0, "y": 0, "width": 640, "height": 440}
        self.right = {**self.left, "x": 640}
        self.options = {"gui": True, "heads": [self.right, self.left]}

    def test_layout_bounds_keep_single_root_window_and_existing_callers(self):
        prior = {"gui": True}
        self.assertIs(private_layout.normalize(self.server, prior), prior)
        arranged = private_layout.normalize(self.server, self.options)
        self.assertEqual((arranged["width"], arranged["height"], arranged["heads"]),
                         (1280, 440, [self.left, self.right]))
        for right in ({"x": 638}, {"x": 641}, {"height": 400}, {"x": True}, {"width": 4000}):
            with self.subTest(right=right), self.assertRaises(LayoutError):
                private_layout.normalize(self.server, {**self.options, "heads": [self.left, {**self.right, **right}]})
        for option in ({"screen":"main"}, {"screen":"ask"}, {"profile":"user"}, {"bus":"user"}, {"width":1000}):
            with self.subTest(option=option), self.assertRaises(LayoutError):
                private_layout.normalize(self.server, {**self.options, **option})
        self.server.HOST_DISPLAY = ":stub"
        with self.assertRaises(LayoutError):
            private_layout.normalize(self.server, self.options)

    def test_changed_heads_cannot_import_a_single_head_probe_or_inverse(self):
        env = {"fingerprint":"same", "root_size":[1280,440], "native_heads":[self.left,self.right]}
        previous = {"environment":"same", "required":True, "transform":{"gain":[1,1], "offset":[20,30]}}
        box = SimpleNamespace(head_layout=env["native_heads"],coordinate_environment=env,coordinate_calibration=previous)
        self.assertFalse(coordinate_mapping.probe_matches({},env))
        self.assertIsNone(coordinate_mapping.correction_verified({},env))
        self.assertEqual(coordinate_mapping.dispatch(box,800,120)[0],[800,120])
        with patch("private_layout.verify"), patch("subprocess.run") as sibling, self.assertRaises(LayoutError) as raised:
            coordinate_mapping.ensure_calibrated(box,LayoutError)
        sibling.assert_not_called()
        self.assertEqual(raised.exception.receipt["input_dispatched"],False)
