"""Ref locks must be recognizable after short writes and interrupted publication."""
import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from capkit import boundary


class RefLockMarkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.addCleanup(self.tmp.cleanup)
        self.gd = Path(self.tmp.name)
        (self.gd / "refs" / "heads").mkdir(parents=True)
        (self.gd / "HEAD").write_text("ref: refs/heads/main\n")
        (self.gd / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
        self.held = boundary._HELD[0]
        boundary._HELD[0] = 1
        self.addCleanup(lambda: boundary._HELD.__setitem__(0, self.held))

    def test_short_writes_survive_stop_after_link_and_can_be_recovered(self):
        child = os.fork()
        if child == 0:
            real_write, real_link = os.write, os.link
            def short_write(fd, data):
                return real_write(fd, data[:1])
            def stop_after_link(src, dst):
                real_link(src, dst)
                os._exit(73)
            with mock.patch.object(boundary.os, "write", side_effect=short_write), mock.patch.object(boundary.os, "link", side_effect=stop_after_link):
                boundary._RefLocks(str(self.gd)).__enter__()
            os._exit(74)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 73)
        lock = self.gd / "HEAD.lock"
        self.assertTrue(boundary._kernels(str(lock)), "a stopped kernel's lock must have the complete marker")
        with boundary._RefLocks(str(self.gd)):
            self.assertTrue(all(boundary._kernels(p) for p in boundary.kernel_locks(str(self.gd))))
        self.assertEqual(boundary.kernel_locks(str(self.gd)), [])

    def test_zero_progress_never_publishes_a_marker(self):
        with mock.patch.object(boundary.os, "write", return_value=0), \
                mock.patch.object(boundary.os, "link") as link:
            with self.assertRaises(boundary.GitFailed):
                with boundary._RefLocks(str(self.gd)):
                    self.fail("a stalled marker must not be published")
            link.assert_not_called()
        self.assertEqual(list(self.gd.glob("capctl-index-*")), [])

    def test_failure_after_partial_write_does_not_publish_any_lock(self):
        real_write = os.write
        calls = 0
        def fail_after_partial(fd, data):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_write(fd, data[:1])
            raise OSError(errno.ENOSPC, "disk full")
        with mock.patch.object(boundary.os, "write", side_effect=fail_after_partial):
            with self.assertRaises(boundary.GitFailed):
                with boundary._RefLocks(str(self.gd)):
                    self.fail("an incomplete marker must never be linked")
        self.assertEqual(boundary.kernel_locks(str(self.gd)), [])
        self.assertEqual(list(self.gd.glob("*.lock")), [])
        self.assertEqual(list(self.gd.glob("capctl-index-*")), [])


if __name__ == "__main__":
    unittest.main()
