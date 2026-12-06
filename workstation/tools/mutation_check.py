#!/usr/bin/env python3
"""Mutation check for the installer's safety guards: switch each guard off in a copy of tools/, run the tests that
are meant to catch it, and require them to fail. Also runs the same tests on the unmodified copy, which must pass.

  python3 -I tools/mutation_check.py [--json OUT] [NAME ...]

Nothing outside a temporary directory (TMPDIR) is touched.
"""
import json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
FILES = ('install.py', 'ocsetup.py', 'safetree.py', 'installtest.py', 'test_install_race.py', 'test_install_safety.py')
R, P = 'test_install_race', 'test_install_safety.Primitives'

# name: (file, original text, mutated text, tests that must fail)
MUTANTS = {
    'root-path-resolved': ('install.py',
        'Path(os.path.abspath(os.path.expanduser(a.target_root))) if a.target_root else None',
        'Path(a.target_root).resolve() if a.target_root else None',
        [f'{R}.HostileTarget.test_target_root_alias_and_ancestor_are_refused_before_install']),
    'root-symlink-followed': ('safetree.py',
        "fd = openat2_beneath(base, self.root.lstrip('/') or '.', O_DIR, 0)",
        'fd = os.open(self.root, O_DIR)',
        [f'{P}.test_root_ancestor_moved_and_aliased_back_is_detected']),
    'root-lock-disabled': ('install.py',
        'fcntl.flock(t.root_fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)',
        'pass',
        [f'{R}.Concurrency.test_replacing_lock_file_does_not_split_target_lock']),
    'walk-follows-symlinks': ('safetree.py',
        'O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC',
        'O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC',
        [f'{R}.HostileTarget.test_symlinked_ancestor_is_refused_not_followed',
         f'{P}.test_symlink_ancestor_and_traversal_rejected']),
    'no-chain-check': ('safetree.py',
        '        """Raise TreeChanged unless root -> ... -> parts is still the chain of directories pinned earlier."""\n',
        '        """Raise TreeChanged unless root -> ... -> parts is still the chain of directories pinned earlier."""\n        return\n',
        [f'{R}.Races.test_every_scenario_stops_without_writing_outside']),
    'no-identity-pin': ('safetree.py',
        'if want is not None and want != ident(st):', 'if False:',
        [f'{P}.test_pinned_directory_replaced_by_another_directory_is_detected']),
    'no-openat2': ('safetree.py',
        "    if OPENAT2['available'] is False:\n        return None\n    how",
        "    if True:\n        return None\n    how",
        [f'{R}.Races.test_every_scenario_stops_without_writing_outside']),
    'rename-may-replace': ('safetree.py', 'RENAME_NOREPLACE = 1', 'RENAME_NOREPLACE = 0',
        [f'{P}.test_existing_same_second_backup_is_not_overwritten',
         f'{R}.Positive.test_existing_entries_are_kept_aside_and_backups_never_overwritten']),
    'create-not-exclusive': ('safetree.py',
        "if self.lstat(dparts + (name,)) is not None or (dparts, name) in self._anonymous:",
        'if False:',
        [f'{P}.test_planted_temporary_name_symlink_cannot_overwrite_external_file',
         f'{R}.HostileTarget.test_planted_temporary_names_are_never_followed']),
    'no-lock': ('install.py',
        'fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)', 'pass',
        [f'{R}.Concurrency.test_second_installer_is_refused_while_one_runs',
         f'{R}.Concurrency.test_install_is_refused_while_verifying']),
    'verify-unlocked': ('install.py', 'locked = self.lock(exclusive=False)', 'locked = None',
        [f'{R}.Concurrency.test_install_is_refused_while_verifying']),
    'no-journal': ('install.py',
        "    def rec(self, obj):\n        sf.write_all",
        "    def rec(self, obj):\n        return\n        sf.write_all",
        [f'{R}.Crash.test_kill9_then_rollback_restores_the_previous_state']),
    'rollback-restarts-from-the-end': ('install.py', '                if k in done:\n', '                if False:\n',
        [f'{R}.Crash.test_kill9_during_rollback_then_rollback_again']),
    'resume-keeps-temps': ('install.py',
        "                removed += self.remove_temp(parts[:-1], rec.get('t') or f'.opencode-setup-{hdr[\"run\"]}-{rec[\"c\"]}.tmp')",
        "                pass",
        [f'{R}.Crash.test_kill9_then_rerun_resumes']),
    'no-undo-on-failure': ('install.py',
        "                self.tree.unlink_if(dparts, name if placed else tmp, tid)",
        "                pass",
        [f'{R}.Races.test_every_scenario_stops_without_writing_outside']),
    'foreign-hardlinks-ignored': ('install.py',
        "        if st.st_nlink <= 1:\n            return 0\n        ours = 0",
        "        if True:\n            return 0\n        ours = 0",
        [f'{R}.HostileTarget.test_foreign_hardlink_with_other_content_is_refused',
         f'{R}.HostileTarget.test_foreign_hardlink_with_snapshot_content_is_not_chmodded']),
    'no-content-check': ('install.py', "if n != r['z'] or h.hexdigest() != r['h']:", 'if False:',
        [f'{R}.Crash.test_corrupt_pack_member_stops_then_retry_with_good_pack']),
    'meta-by-path': ('install.py',
        "                        self.move_aside(i, parts, fst)\n                        self.counts['meta'] += 1\n                        return 'write'",
        "                        os.chmod(self.dest(r['p']), r['m'])\n                        self.counts['meta'] += 1\n                        return 'ok'",
        [f'{R}.Positive.test_matching_file_with_other_mode_is_replaced_with_preimage']),
    'namespace-kernel-disabled': ('safetree.py',
        'or _syscall(ctypes.c_long(446), ctypes.c_int(rules), 0) < 0', 'or False',
        ['test_install_safety.KernelTransactions.test_all_namespace_operations_reject_a_moved_out_directory']),
    'anonymous-file-disabled': ('safetree.py',
        'join(dparts), os.O_RDWR | os.O_TMPFILE | os.O_CLOEXEC', 'join(dparts + (name,)), O_CREATE',
        ['test_install_safety.KernelTransactions.test_anonymous_staging_has_no_visible_partial_file']),
    'metadata-postcheck-disabled': ('safetree.py',
        '            set_meta(fd, mode, mtime_ns)\n            check()', '            set_meta(fd, mode, mtime_ns)\n            pass',
        ['test_install_safety.KernelTransactions.test_directory_metadata_preimage_is_restored_if_moved_at_syscall']),
    'verify-trusts-pins': ('install.py',
        '                    self.tree.reset()  # verify what the paths lead to now', '                    pass  #',
        [f'{R}.Races.test_every_scenario_stops_without_writing_outside']),
    'no-index-validation': ('install.py', '        self.validate_rows()\n', '        pass\n',
        [f'{R}.HostileTarget.test_unsafe_or_conflicting_index_is_refused_before_writing']),
}


def run_tests(tools, tests, tmp):
    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTHON')}
    env.update(TMPDIR=str(tmp), PYTHONDONTWRITEBYTECODE='1')
    t0 = time.monotonic()
    try:
        p = subprocess.run([sys.executable, '-m', 'unittest', *tests], cwd=tools, env=env, capture_output=True,
                           text=True, timeout=900)
        rc, tail = p.returncode, (p.stdout + p.stderr)[-1500:]
    except subprocess.TimeoutExpired:
        rc, tail = 'timeout', ''
    return rc, round(time.monotonic() - t0, 1), tail


def main():
    args = sys.argv[1:]
    out = None
    if args[:1] == ['--json']:
        out, args = args[1], args[2:]
    names = args or list(MUTANTS)
    results = {}
    with tempfile.TemporaryDirectory(prefix='ocsetup-mutants-') as tmp:
        tmp = Path(tmp)
        for name in ['(unmodified)'] + names:
            d = tmp / name.strip('()') / 'tools'
            d.mkdir(parents=True)
            for f in FILES:
                shutil.copy2(TOOLS / f, d / f)
            if name == '(unmodified)':
                tests = sorted({t for m in MUTANTS.values() for t in m[3]})
            else:
                f, old, new, tests = MUTANTS[name]
                text = (d / f).read_text()
                if text.count(old) != 1:
                    results[name] = {'status': 'MUTATION-NOT-APPLIED', 'file': f}
                    print(f'{name:28s} MUTATION-NOT-APPLIED ({f})', flush=True)
                    continue
                (d / f).write_text(text.replace(old, new))
            work = tmp / name.strip('()') / 'work'
            work.mkdir()
            rc, secs, tail = run_tests(d, tests, work)
            if name == '(unmodified)':
                status = 'PASS' if rc == 0 else 'BASELINE-FAILS'
            else:
                status = 'KILLED' if rc != 0 else 'SURVIVED'
            results[name] = {'status': status, 'returncode': rc, 'seconds': secs, 'tests': tests,
                             'tail': tail if status in ('SURVIVED', 'BASELINE-FAILS') else tail[-400:]}
            print(f'{name:28s} {status:10s} rc={rc} {secs}s', flush=True)
            shutil.rmtree(tmp / name.strip('()'), ignore_errors=True)
    if out:
        Path(out).write_text(json.dumps(results, indent=1))
    bad = [n for n, r in results.items() if r['status'] not in ('PASS', 'KILLED')]
    print('all mutants killed' if not bad else f'not killed / not applied: {bad}')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
