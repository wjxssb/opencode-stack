import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { parseShell, shellTargets, nativeTargets, checkTarget, journal } from './policy.js'

const parser = '/home/frank/.local/share/opencode-plugins/inline-reviewer/model-authority-51ada28ee4c1/src/vendor/mvdan-sh.cjs'
const syntax = parseShell(parser)
test('real AST distinguishes output redirects from descriptor duplication and document data', () => {
  const home = '/home/fixture'
  assert.deepEqual(shellTargets('printf ok > rogue.txt', home, syntax).targets, [home + '/rogue.txt'])
  assert.deepEqual(shellTargets('printf ok 2>&1; printf "a & b > fake.txt"', home, syntax).targets, [])
  assert.deepEqual(shellTargets("cat <<'DOC'\nmkdir fake; nohup foo &\nDOC", home, syntax).targets, [])
  assert.deepEqual(shellTargets('# mkdir fake\nprintf ok && printf end', home, syntax).targets, [])
  assert.deepEqual(shellTargets('printf ok >> more.txt; printf ok &> all.txt', home, syntax).targets, [home + '/more.txt', home + '/all.txt'])
})
test('obvious file producers are resolved without interpreting Python or changing workdirs', () => {
  const cwd = '/home/fixture'
  assert.deepEqual(shellTargets('mkdir -p new/evidence; touch another.txt; curl -o text.md https://example.com', cwd, syntax).targets,
    [cwd + '/new/evidence', cwd + '/another.txt', cwd + '/text.md'])
  assert.equal(shellTargets('cd /tmp; touch okay.txt', cwd, syntax).coverage, 'partial-dynamic')
  assert.deepEqual(shellTargets('cd /tmp; touch okay.txt', cwd, syntax).targets, [])
  assert.equal(shellTargets('python3 -c "print(123)"', cwd, syntax).coverage, 'partial-dynamic')
})
test('native patch destinations include moves; user paths and symlink aliases follow the same policy', () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'oc-files-policy-'))
  try {
    const home = path.join(temp, 'home'); fs.mkdirSync(home)
    fs.mkdirSync(path.join(home, 'opencode')); fs.mkdirSync(path.join(home, 'project'))
    fs.symlinkSync(home, path.join(temp, 'alias'))
    assert.match(checkTarget(path.join(home, 'rogue/a.txt'), home), /Refused, nothing ran/)
    assert.match(checkTarget(path.join(temp, 'alias/rogue/a.txt'), home), /Refused, nothing ran/)
    assert.equal(checkTarget(path.join(home, 'project/source.ts'), home), null)
    assert.equal(checkTarget(path.join(home, 'opencode/work/a/logs/a.log'), home), null)
    assert.equal(checkTarget(path.join(home, 'requested.pdf'), home, [path.join(home, 'requested.pdf')]), null)
    assert.match(checkTarget(path.join(home, '.config/opencode/config.bak-new'), home), /backups/)
    assert.deepEqual(nativeTargets('patch', { patchText: '*** Begin Patch\n*** Add File: new.txt\n+a\n*** Update File: old.txt\n*** Move to: moved.txt\n*** End Patch' }, home),
      ['new.txt', 'old.txt', 'moved.txt'].map(p => path.join(home, p)))
  } finally { fs.rmSync(temp, { recursive: true }) }
})
test('journal records provenance and target paths without input/output/secret contents', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'oc-files-journal-'))
  try {
    journal(root, { sessionID: 'ses_fixture', id: 'call_fixture', tool: 'shell', status: 'completed', input: { command: 'SECRET-FIXTURE' } }, ['/fixture/output'], 'static-targets-only')
    const day = fs.readdirSync(path.join(root, 'records'))[0]
    const file = path.join(root, 'records', day, 'operations.jsonl')
    const text = fs.readFileSync(file, 'utf8'); assert.equal(text.includes('SECRET-FIXTURE'), false)
    assert.equal(JSON.parse(text).session, 'ses_fixture')
    assert.equal(fs.statSync(file).mode & 0o777, 0o600)
  } finally { fs.rmSync(root, { recursive: true }) }
})

test('controller exception is a single literal CLI call with no shell escape or alternate home', async()=>{
  const {controllerCommand}=await import('./policy.js')
  const home='/tmp/fixture',cli='/opt/release/files.py'
  assert.equal(controllerCommand('opencode-files new demo',syntax,home,cli),true)
  // The exact command a BYTES_DRIFT refusal names has to pass the shell gate it is run through.
  assert.equal(controllerCommand("opencode-files accept art_0123456789abcdef --expect 3 --reason 'the current bytes are intended'",syntax,home,cli),true)
  // So do the commands a folded doctor finding names, with a path that needs quoting.
  assert.equal(controllerCommand('opencode-files doctor --json --code UNREGISTERED_DURABLE_FILE --under /tmp/fixture/opencode/work/task',syntax,home,cli),true)
  assert.equal(controllerCommand(`opencode-files doctor --json --code UNREGISTERED_LIFECYCLE_FILE --under '/tmp/fixture/opencode/archive/it'"'"'s 中文'`,syntax,home,cli),true)
  assert.equal(controllerCommand('opencode-files doctor --json --details',syntax,home,cli),true)
  assert.equal(controllerCommand('opencode-files doctor | cat',syntax,home,cli),false)
  assert.equal(controllerCommand('opencode-files doctor > /tmp/anything',syntax,home,cli),false)
  assert.equal(controllerCommand('opencode-files --home /home/frank doctor',syntax,home,cli),false)
  assert.equal(controllerCommand('OPENCODE_WORKSPACE_AGENT=build opencode-files doctor',syntax,home,cli),false)
  assert.equal(controllerCommand("OPENCODE_WORKSPACE_AGENT='build' OPENCODE_WORKSPACE_SESSION='ses_x' /opt/release/files.py doctor",syntax,home,cli,true),true)
  assert.equal(controllerCommand('opencode-files $(echo doctor)',syntax,home,cli),false)
  assert.deepEqual(shellTargets('rm /managed/a; mv /managed/b /tmp/c',home,syntax).targets,['/managed/a','/managed/b','/tmp/c'])
})

test('scalar workspace variables preserve one controller invocation and actual actor correlation',async()=>{
  const {controllerCommand,correlateController}=await import('./policy.js')
  const home='/tmp/fixture',cli='/opt/release/files.py'
  const cmd='WORK=/tmp/fixture/opencode/work/task\nopencode-files register "$WORK/evidence/a" --from "$WORK/tmp/a"'
  assert.equal(controllerCommand(cmd,syntax,home,cli),true)
  const trusted=correlateController(cmd,syntax,home,cli,{agent:'build',sessionID:'ses_real',id:'call_real'})
  assert.equal(controllerCommand(trusted,syntax,home,cli,true),true)
  assert.match(trusted,/OPENCODE_WORKSPACE_SESSION='ses_real'/)
  assert.equal(controllerCommand('WORK=$(touch /tmp/escape); opencode-files doctor',syntax,home,cli),false)
  assert.equal(controllerCommand('opencode-files ${VAR@P}',syntax,home,cli),false)
  assert.equal(controllerCommand('HOME=/other opencode-files doctor',syntax,home,cli),false)
  assert.equal(controllerCommand('WORK=/tmp\nopencode-files doctor > "$WORK/file"',syntax,home,cli),false)
  assert.equal(controllerCommand('opencode-files register "$PATH"; touch /tmp/escape',syntax,home,cli),false)
})

test('a refused controller mutation names what this command has', async () => {
  const { assertControllerShape } = await import('./policy.js')
  const refuse = command => {
    try { assertControllerShape(command, syntax, '/home', '/usr/local/bin/opencode-files') } catch (error) { return error.message }
    return ''
  }
  assert.match(refuse('for f in a b; do opencode-files move "$f" /x; done'), /found: a loop/)
  assert.match(refuse('opencode-files move /a /b | tee /tmp/x'), /a pipeline or && chain/)
  assert.match(refuse('opencode-files move /a /b; echo done'), /found: appended commands/)
  assert.match(refuse('opencode-files move /a /b; echo done'), /Run it alone: opencode-files move \/a \/b\./)
})

test('output shaping around one controller call is dropped, everything else still refuses', async () => {
  const { normalizeControllerCommand } = await import('./policy.js')
  const cli = '/usr/local/bin/opencode-files'
  const bare = command => normalizeControllerCommand(command, syntax, '/home', cli)
  assert.equal(bare('opencode-files register ~/opencode/work/x/deliverables/笔记.pdf 2>&1 | head -30'), 'opencode-files register ~/opencode/work/x/deliverables/笔记.pdf')
  assert.equal(bare('opencode-files register /a/b.pdf 2>/dev/null'), 'opencode-files register /a/b.pdf')
  assert.equal(bare('opencode-files move /a /b 2>&1 | grep -v warn | tail -5'), 'opencode-files move /a /b')
  assert.equal(bare('opencode-files move /a /b'), null)                       // already bare: nothing to change
  assert.equal(bare('opencode-files move /a /b | tee /tmp/x'), null)          // tee writes a file
  assert.equal(bare('opencode-files move /a /b > /tmp/receipt.txt'), null)    // a real output file
  assert.equal(bare('opencode-files move /a /b && echo ok'), null)
  assert.equal(bare('opencode-files move /a /b | head -n "$(rm -rf /x)"'), null)
  assert.equal(bare('cat list | opencode-files move /a /b'), null)
})

test('read-only controller calls chained around one change run the change alone (2026-11-09)', async () => {
  const { normalizeControllerCommand, assertControllerShape } = await import('./policy.js')
  const cli = '/usr/local/bin/opencode-files'
  const bare = command => normalizeControllerCommand(command, syntax, '/home', cli)
  // The call agents kept writing: status first, then new; it was refused with "nothing ran" every time.
  assert.equal(bare('opencode-files status && opencode-files new agent-3d-pipeline --session ses_e3e3a2e6bffe7NOFHW6QR6Bb2L'),
    'opencode-files new agent-3d-pipeline --session ses_e3e3a2e6bffe7NOFHW6QR6Bb2L')
  assert.equal(bare('opencode-files status; opencode-files new x'), 'opencode-files new x')
  assert.equal(bare('opencode-files --json status && opencode-files inspect /a && opencode-files register /a/b.pdf 2>&1 | head -5'),
    'opencode-files register /a/b.pdf')
  assert.equal(bare('opencode-files status && opencode-files inspect /a'), null)   // nothing changes: it runs as written
  assert.equal(bare('opencode-files new a && opencode-files new b'), null)        // two changes: each needs its receipt
  assert.equal(bare('cd /tmp && opencode-files new a'), null)
  assert.equal(bare('opencode-files status || opencode-files new a'), null)
  assert.equal(bare('opencode-files status && rm -rf /x && opencode-files new a'), null)
  assert.equal(bare('opencode-files move /a /b && echo ok'), null)
  // As the execute.before hook runs them: normalize first, then the shape check.
  const hook = command => {
    const command2 = bare(command) ?? command
    try { assertControllerShape(command2, syntax, '/home', cli); return command2 } catch (error) { return error.message.split(':')[0] }
  }
  assert.equal(hook('opencode-files status && opencode-files new x'), 'opencode-files new x')
  assert.equal(hook('opencode-files new a && opencode-files new b'), 'FILES_CONTROLLER_SHAPE')
  assert.equal(hook('cd /tmp && opencode-files new a'), 'FILES_CONTROLLER_SHAPE')
})

test('a command says which of its targets it takes away or changes in place; the rest it only adds', () => {
  const cwd = '/w'
  const alters = command => shellTargets(command, cwd, syntax).alters
  assert.deepEqual(alters('mkdir -p a/b; touch c; cp x d; printf ok > e; tee f; install -d g; curl -o h https://example.com'), [])
  assert.deepEqual(alters('rm -rf a; rmdir b; truncate -s 0 c; chmod 600 d; chown me e'), ['a', 'b', 'c', 'd', 'e'].map(n => cwd + '/' + n))
  // mv takes its sources away and adds at its destination.
  assert.deepEqual(shellTargets('mv a b dest', cwd, syntax), { targets: ['/w/a', '/w/b', '/w/dest'], alters: ['/w/a', '/w/b'], coverage: 'static-targets-only' })
  assert.deepEqual(shellTargets('mv -t dest a b', cwd, syntax).alters, ['/w/a', '/w/b'])
})

test('shell writes: adding is free in every work package; what exists there, closed packages and undescribed folders are not', async () => {
  const { shellRefusal, managedTarget } = await import('./policy.js')
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'oc-files-orderly-'))
  try {
    const root = path.join(temp, 'opencode'), work = path.join(root, 'work')
    const pkg = (name, state) => {
      const dir = path.join(work, name)
      for (const part of ['evidence', 'deliverables', 'source', 'tmp']) fs.mkdirSync(path.join(dir, part), { recursive: true })
      fs.writeFileSync(path.join(dir, 'task.json'), JSON.stringify({ state }))
      return dir
    }
    const mine = pkg('2026-11-10-mine-aaaaaa', 'active'), theirs = pkg('2026-11-09-theirs-bbbbbb', 'active'), closed = pkg('2026-11-08-closed-cccccc', 'complete')
    fs.writeFileSync(path.join(theirs, 'evidence/old.txt'), 'recorded')
    fs.mkdirSync(path.join(theirs, 'acceptance/run-1'), { recursive: true })
    const check = (target, alter = false) => shellRefusal(target, alter, root, [mine])
    // The session's own packages: anything, as before.
    assert.equal(check(path.join(mine, 'evidence/new.txt')), undefined)
    assert.equal(check(path.join(mine, 'evidence'), true), undefined)
    // The case of 2026-11-10: evidence for a project folder that lives inside another package.
    assert.equal(check(path.join(theirs, 'acceptance/run-11/evidence')), undefined)
    assert.equal(check(path.join(theirs, 'acceptance/run-11/evidence/screen.mp4')), undefined)
    // New files in another active package's recorded folders are adopted when it is finished.
    assert.equal(check(path.join(theirs, 'evidence/new.txt')), undefined)
    assert.equal(check(path.join(theirs, 'evidence')), undefined)
    assert.equal(check(path.join(theirs, 'source/any'), true), undefined)
    // What is already there keeps its history.
    assert.match(check(path.join(theirs, 'evidence/old.txt')), /already exists in another work package.*write\/edit.*opencode-files continue .*theirs-bbbbbb$/)
    assert.match(check(path.join(theirs, 'evidence/old.txt'), true), /Adding files and folders there is free.*move\/archive by artifact ID.*or after you take the package over: opencode-files continue/)
    assert.match(check(path.join(theirs, 'acceptance'), true), /is already in another work package.*is for whoever holds the package: take the package over: opencode-files continue/)
    assert.match(check(theirs, true), /is already in another work package/)
    assert.match(check(path.join(theirs, 'task.json')), /generated view of that work package/)
    assert.match(check(path.join(theirs, 'HANDOFF.md'), true), /generated view of that work package/)
    assert.equal(check(path.join(theirs, 'evidence/missing.txt'), true), undefined)
    // A closed package records nothing by itself; its other folders stay free.
    assert.match(check(path.join(closed, 'evidence/new.txt')), /closed work package \(complete\).*opencode-files continue .*closed-cccccc \(it becomes your \$OPENCODE_WORK\).*register <destination> --from <file>$/)
    assert.equal(check(path.join(closed, 'notes/new.txt')), undefined)
    assert.equal(check(path.join(closed, 'tmp/new.txt')), undefined)
    // A new entry directly in work/ has no description.
    assert.match(check(path.join(work, '2026-11-10-My Notes/a.txt')), new RegExp('not inside a work package.*Use yours \\(' + mine + '\\).*opencode-files new my-notes$'))
    assert.match(shellRefusal(path.join(work, 'loose.txt'), false, root), /Use yours \(\$OPENCODE_WORK\).*opencode-files new loose-txt$/)
    // The ledger's own stores, and everything outside the work tree.
    assert.match(check(path.join(root, 'control/operations.jsonl')), /is in control, which the workspace ledger owns/)
    assert.match(check(path.join(root, 'archive/x'), true), /is in archive/)
    assert.equal(check(path.join(root, 'ops/script.py')), undefined)
    assert.equal(check('/tmp/elsewhere'), undefined)
    // Native write/edit keep running through the controller wherever they land in a package.
    assert.equal(managedTarget(path.join(theirs, 'acceptance/run-11/notes.md'), root), "a work package's durable files")
    assert.equal(managedTarget(path.join(theirs, 'tmp/x'), root), undefined)
  } finally { fs.rmSync(temp, { recursive: true }) }
})
