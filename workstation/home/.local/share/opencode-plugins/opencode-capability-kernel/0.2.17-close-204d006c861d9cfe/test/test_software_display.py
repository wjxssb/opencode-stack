import os
import unittest
from unittest import mock

from capkit import boundary


class SoftwareDisplay(unittest.TestCase):
    def test_only_software_xephyr_gets_the_fixed_vendor_manifest(self):
        key = "__EGL_VENDOR_LIBRARY_FILENAMES"
        with mock.patch.dict(os.environ, {key: "/tmp/other.json", "LIBGL_ALWAYS_SOFTWARE": "1"}), \
             mock.patch.object(boundary.subprocess, "Popen") as popen, \
             mock.patch.object(boundary.os.path, "isfile", return_value=True) as present:
            def vendor(name):
                boundary.host_popen([boundary.HOST[name]])
                return popen.call_args.kwargs["env"].get(key)
            self.assertEqual(vendor("Xephyr"), "/usr/share/glvnd/egl_vendor.d/50_mesa.json")
            self.assertIsNone(vendor("systemctl"))
            present.return_value = False
            self.assertIsNone(vendor("Xephyr"))
            present.return_value = True
            os.environ.pop("LIBGL_ALWAYS_SOFTWARE")
            self.assertIsNone(vendor("Xephyr"))
