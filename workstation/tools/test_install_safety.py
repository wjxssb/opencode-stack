"""Unit tests of the no-follow, fd-anchored primitives in tools/safetree.py that tools/install.py writes through.

The five hazards of the earlier path-based installer each have a case here (symlinked ancestors and traversal, a
planted temporary name, an existing same-second backup, an external hard link, a dangling secret link); the
end-to-end versions run the real installer in test_install_race.py.
"""
import ctypes, errno, os, stat, tempfile, unittest
from pathlib import Path

import safetree as sf
import installtest as it


class Primitives(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'target'
        self.root.mkdir()
        self.outside = Path(self.tmp.name) / 'outside'
        self.outside.mkdir()
        self.tree = sf.Tree(self.root)
        self.addCleanup(self.tree.close)

    def test_root_and_root_ancestor_symlinks_are_refused(self):
        alias = Path(self.tmp.name) / 'alias'
        alias.symlink_to(self.outside, target_is_directory=True)
        for root in (alias, alias / 'new-target'):
            with self.assertRaises(sf.UnsafePath):
                sf.Tree(root, create=True)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_moved_root_replaced_by_link_to_original_is_detected(self):
        moved = self.outside / 'moved-root'
        os.rename(self.root, moved)
        self.root.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(sf.TreeChanged):
            self.tree.check(())
        self.assertEqual(list(moved.iterdir()), [])

    def test_root_ancestor_moved_and_aliased_back_is_detected(self):
        parent = Path(self.tmp.name) / 'parent'
        root = parent / 'nested'
        root.mkdir(parents=True)
        tree = sf.Tree(root)
        self.addCleanup(tree.close)
        moved = self.outside / 'moved-parent'
        parent.rename(moved)
        parent.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(sf.TreeChanged):
            tree.check(())
        self.assertEqual(list((moved / 'nested').iterdir()), [])

    def test_openat2_unavailable_never_falls_back_to_unconfined_create(self):
        saved = dict(sf.OPENAT2)
        self.addCleanup(sf.OPENAT2.update, saved)
        sf.OPENAT2['available'] = False
        with self.assertRaises(sf.UnsafePath):
            self.tree.create((), 'must-not-exist')
        with self.assertRaises(sf.UnsafePath):
            self.tree.check(())
        self.assertFalse((self.root / 'must-not-exist').exists())

    def test_symlink_ancestor_and_traversal_rejected(self):
        (self.root / 'alias').symlink_to(self.outside, target_is_directory=True)
        for rel in ('../outside/owned.txt', '/outside/owned.txt', '.', 'a//b', 'a/./b', 'x\0y', 'a/' + 'n' * 256):
            with self.assertRaises(sf.UnsafePath):
                sf.split(rel)
        with self.assertRaises(sf.UnsafePath):
            self.tree.dir(sf.split('alias/sub'), create=True)
        with self.assertRaises(sf.UnsafePath):
            self.tree.create(sf.split('alias'), 'owned.txt')
        with self.assertRaises(sf.UnsafePath):
            self.tree.lstat(sf.split('alias/owned.txt'))
        (self.root / 'file').write_bytes(b'x')
        with self.assertRaises(sf.UnsafePath):
            self.tree.dir(sf.split('file/sub'), create=True)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_planted_temporary_name_symlink_cannot_overwrite_external_file(self):
        victim = self.outside / 'victim'
        victim.write_bytes(b'keep')
        (self.root / '.file.opencode-setup-tmp').symlink_to(victim)
        with self.assertRaises(FileExistsError):
            self.tree.create((), '.file.opencode-setup-tmp')
        self.assertEqual(victim.read_bytes(), b'keep')
        os.close(self.tree.create((), '.file.opencode-setup-other'))
        self.assertFalse((self.root / '.file.opencode-setup-other').is_symlink())

    def test_existing_same_second_backup_is_not_overwritten(self):
        (self.root / 'file').write_bytes(b'current')
        (self.root / 'file.before').write_bytes(b'previous')
        with self.assertRaises(FileExistsError):
            self.tree.rename_noreplace((), 'file', 'file.before')
        self.assertEqual((self.root / 'file.before').read_bytes(), b'previous')
        self.tree.rename_noreplace((), 'file', 'file.before-1')
        self.assertEqual((self.root / 'file.before-1').read_bytes(), b'current')

    def test_existing_external_hardlink_is_seen_and_only_removed_by_identity(self):
        victim = self.outside / 'victim'
        victim.write_bytes(b'keep')
        victim.chmod(0o600)
        os.link(victim, self.root / 'file')
        fd, st = self.tree.open_read(('file',))
        os.close(fd)
        self.assertEqual(st.st_nlink, 2)  # what install.py's foreign_links() sees before it would touch it
        self.assertFalse(self.tree.unlink_if((), 'file', (st.st_dev, st.st_ino + 1)))
        self.assertTrue((self.root / 'file').exists())
        self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o600)

    def test_dangling_secret_symlink_is_not_followed(self):
        (self.root / 'key').symlink_to(self.outside / 'new-secret')
        self.assertTrue(stat.S_ISLNK(self.tree.lstat(('key',)).st_mode))
        with self.assertRaises(sf.UnsafePath):
            self.tree.open_read(('key',))
        with self.assertRaises(FileExistsError):
            self.tree.create((), 'key')
        self.assertFalse((self.outside / 'new-secret').exists())

    def test_pinned_directory_replaced_by_another_directory_is_detected(self):
        self.tree.dir(sf.split('a/b'), create=True)
        os.rename(self.root / 'a/b', self.root / 'a/b-moved')
        (self.root / 'a/b').mkdir()
        with self.assertRaises(sf.TreeChanged):
            self.tree.check(sf.split('a/b'))
        small = sf.Tree(self.root, cache=1)
        self.addCleanup(small.close)
        small.dir(sf.split('a/b'))
        small.dir(sf.split('a/b-moved'))  # evicts a/b from the one-entry cache
        os.rename(self.root / 'a/b', self.root / 'a/b2')
        os.rename(self.root / 'a/b-moved', self.root / 'a/b')
        with self.assertRaises(sf.TreeChanged):
            small.dir(sf.split('a/b'))  # walking again finds another inode than the pinned one

    def test_directory_moved_out_after_check_cannot_keep_a_new_file(self):
        self.tree.dir(sf.split('a/b'), create=True)
        os.rename(self.root / 'a/b', self.outside / 'moved')
        (self.root / 'a/b').symlink_to(self.outside / 'moved')
        with self.assertRaises(sf.TreeChanged):
            fd = self.tree.create(sf.split('a/b'), 'new')
            os.close(fd)
            self.tree.check(sf.split('a/b'))  # without openat2 the check after creation is what catches it
        if sf.OPENAT2['available']:
            self.assertEqual(os.listdir(self.outside / 'moved'), [])  # with openat2 nothing was ever created

    def test_directory_replaced_by_real_directory_gets_no_stray_file(self):
        self.tree.dir(sf.split('a/b'), create=True)
        os.rename(self.root / 'a/b', self.root / 'a/old')
        (self.root / 'a/b').mkdir()
        try:
            fd = self.tree.create(sf.split('a/b'), 'new')
        except sf.TreeChanged:
            pass
        else:  # no openat2 here: created in the pinned directory, which the check then reports
            os.close(fd)
            self.assertFalse(sf.OPENAT2['available'])
            self.assertEqual(os.listdir(self.root / 'a/old'), ['new'])
            with self.assertRaises(sf.TreeChanged):
                self.tree.check(sf.split('a/b'))
            return
        self.assertEqual(os.listdir(self.root / 'a/b'), [])
        self.assertEqual(os.listdir(self.root / 'a/old'), [])

    def test_unreadable_directory_mode_is_set_through_its_own_inode(self):
        d = self.root / 'locked'
        d.mkdir()
        d.chmod(0o300)  # searchable, not readable: walked with O_PATH
        fd = self.tree.dir(('locked',))
        sf.set_meta(fd, 0o700, 123_000_000_000)
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(d.stat().st_mtime_ns, 123_000_000_000)

    def test_fifo_is_refused_without_blocking(self):
        os.mkfifo(self.root / 'pipe')
        with self.assertRaises(sf.UnsafePath):
            self.tree.open_read(('pipe',))

    def test_forget_without_subtree_is_constant_time_and_exact(self):
        for k in range(200):
            self.tree.dir(sf.split(f'many/d{k:03d}/x'), create=True)
        self.tree.rmdir(sf.split('many/d007'), 'x')  # removing an empty directory forgets just that one
        self.assertIsNone(self.tree.pinned(sf.split('many/d007/x')))
        self.assertIsNotNone(self.tree.pinned(sf.split('many/d007')))
        before = len(self.tree._ids)
        self.tree.forget(sf.split('many/d008/x'), subtree=False)
        self.assertEqual(len(self.tree._ids), before - 1)
        self.assertIsNotNone(self.tree.pinned(sf.split('many/d009/x')))
        self.tree.forget(sf.split('many'))  # the whole subtree
        self.assertIsNone(self.tree.pinned(sf.split('many/d009/x')))
        self.assertIsNone(self.tree.pinned(sf.split('many')))

    def test_eperm_from_one_file_does_not_switch_openat2_off(self):
        if not sf._openat2_works(self.tree.root_fd):
            self.skipTest('openat2 not available here')
        saved = dict(sf.OPENAT2)
        self.addCleanup(sf.OPENAT2.update, saved)
        sf.OPENAT2['available'] = None
        real = sf._syscall

        def eperm_once(*a):  # the first call answers EPERM for that file, as an immutable directory would
            sf._syscall = real
            ctypes.set_errno(errno.EPERM)
            return -1
        sf._syscall = eperm_once
        self.addCleanup(setattr, sf, '_syscall', real)
        with self.assertRaises(PermissionError):
            sf.openat2_beneath(self.tree.root_fd, 'f', os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        self.assertIsNone(sf.OPENAT2['available'])  # still in use; a later call goes through openat2
        os.close(self.tree.create((), 'g'))
        self.assertTrue(sf.OPENAT2['available'])

    def test_reset_forgets_pins_so_the_current_tree_is_seen(self):
        self.tree.dir(sf.split('a/b'), create=True)
        os.rename(self.root / 'a/b', self.root / 'a/old')
        (self.root / 'a/b').symlink_to(self.outside)
        self.tree.reset()
        with self.assertRaises(sf.UnsafePath):
            self.tree.lstat(sf.split('a/b/x'))


if __name__ == '__main__':
    unittest.main()

class KernelTransactions(unittest.TestCase):
    setUp = Primitives.setUp

    def test_all_namespace_operations_reject_a_moved_out_directory(self):
        # Invoke the actual worker at the boundary, after any caller-side check could have raced.
        self.tree.dir(('victim',), create=True)
        fd = self.tree.dir(('victim',))
        (self.root/'victim/keep').write_text('unchanged')
        (self.root/'victim/empty').mkdir()
        (self.root/'source').write_text('source')
        anonymous = self.tree.create((), 'tmp')
        os.write(anonymous, b'complete')
        os.rename(self.root/'victim', self.outside/'moved')
        before = it.outside_state(self.outside)
        for op, args, fds in (
            ('mkdir', ['newdir', 0o700], [fd]),
            ('symlink', ['source', 'newlink'], [fd]),
            ('link', ['source', 'hard'], [self.tree.root_fd, fd]),
            ('publish', ['newfile'], [anonymous, fd]),
            ('rename', ['source', 'renamed', 1], [self.tree.root_fd, fd]),
            ('unlink', ['keep'], [fd]),
            ('rmdir', ['empty'], [fd]),
        ):
            with self.subTest(operation=op), self.assertRaises((sf.TreeChanged, OSError)):
                self.tree._mutate(op, args, fds)
            self.assertEqual(it.outside_state(self.outside), before)
        os.close(anonymous)

    def test_anonymous_staging_has_no_visible_partial_file(self):
        fd = self.tree.create((), 'stage')
        try:
            os.write(fd, b'partial')
            self.assertFalse((self.root/'stage').exists())
            os.write(fd, b'-complete')
            sf.set_meta(fd, 0o640, 1700000000000000000)
            self.tree.rename_noreplace((), 'stage', 'result')
            self.assertEqual((self.root/'result').read_bytes(), b'partial-complete')
            self.assertEqual(stat.S_IMODE((self.root/'result').stat().st_mode), 0o640)
        finally:
            os.close(fd)

    def test_directory_metadata_preimage_is_restored_if_moved_at_syscall(self):
        from unittest.mock import patch
        fd = self.tree.dir(('dir',), create=True)
        before = os.fstat(fd)
        real, fired = sf.set_meta, []
        def raced(handle, mode=None, mtime_ns=None, atime_ns=None):
            if not fired:
                fired.append(True)
                os.rename(self.root/'dir', self.outside/'moved')
            return real(handle, mode, mtime_ns, atime_ns)
        with patch.object(sf, 'set_meta', raced), self.assertRaises(sf.TreeChanged):
            self.tree.guarded_meta(('dir',), fd, 0o777, 1234)
        after = (self.outside/'moved').stat()
        self.assertEqual((stat.S_IMODE(after.st_mode), after.st_atime_ns, after.st_mtime_ns),
                         (stat.S_IMODE(before.st_mode), before.st_atime_ns, before.st_mtime_ns))
