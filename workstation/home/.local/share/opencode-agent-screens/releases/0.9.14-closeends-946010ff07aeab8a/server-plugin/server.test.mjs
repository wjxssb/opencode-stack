import assert from "node:assert/strict"
import test from "node:test"
import plugin, { AGENT_DISPLAY, before, commands, namesAdb, outOfSight, toolBefore } from "./server.js"

const refused = (cmd) => assert.match(outOfSight(cmd) ?? "", /^Out of sight: /, cmd)
const allowed = (cmd) => assert.equal(outOfSight(cmd), null, cmd)

test("the emulator the user could not find (2026-11-29) is refused, in words that say what to do", () => {
  const cmd = "nohup ~/.local/opt/android-sdk/emulator/emulator -avd ocw_round -no-window -no-audio -no-boot-anim > /tmp/emu.log 2>&1 &"
  const why = outOfSight(cmd)
  assert.match(why, /-no-window/)
  assert.match(why, /side panel/)
  refused("qemu-system-x86_64-headless -avd ocw_round")
  refused("qemu-system-x86_64 -nographic disk.img")
  refused("qemu-system-x86_64 -display none disk.img")
  allowed("emulator -avd ocw_round -no-audio")
  allowed("emulator -list-avds")
})

test("screens of their own, headless browsers and programs without their interface are refused", () => {
  for (const cmd of [
    "xvfb-run -a python3 app.py",
    "Xvfb :99 -screen 0 1280x720x24 &",
    "sudo -u someone Xvfb :5",
    "google-chrome --headless=new --screenshot https://example.com",
    "chromium --headless --dump-dom https://x.org",
    "firefox -headless https://x.org",
    "blender -b scene.blend -o out -f 1",
    "blender --background --python s.py",
    "gimp -i -b '(gimp-quit 0)'",
    "gimp-console-2.10 -b x",
    "soffice --headless",
    "scrcpy --no-window -s emulator-5554",
    "VBoxHeadless --startvm win10",
    "VBoxManage startvm win10 --type headless",
    "npx playwright test",
    "QT_QPA_PLATFORM=offscreen ./app",
    "SDL_VIDEODRIVER=dummy ./game",
    "MOZ_HEADLESS=1 firefox",
    "DISPLAY=:0 xdotool click 1",
    "export DISPLAY=:1; gimp",
    "env DISPLAY=:99 kitty",
  ]) refused(cmd)
})

test("what has no window to show, or shows it on the agent screen, stays allowed", () => {
  for (const cmd of [
    "grep -rn -- --headless src/",
    "rg 'headless' .",
    "echo DISPLAY=:0",
    "soffice --headless --convert-to pdf a.docx",
    "libreoffice --headless --cat a.docx",
    "blender scene.blend",
    "gimp picture.png",
    "google-chrome https://example.com",
    "npx playwright test --headed",
    `DISPLAY=${AGENT_DISPLAY} xdotool search --name x`,
    "Xephyr :340 -screen 800x600",
    "DISPLAY= git commit -m x",
    "adb -s emulator-5554 shell input tap 219 300",
    "cat > /tmp/notes.txt",
  ]) allowed(cmd)
})

test("wrappers and nested shells are looked through", () => {
  refused("timeout 30 xvfb-run python3 a.py")
  refused("env -u WAYLAND_DISPLAY google-chrome --headless")
  refused("systemd-run --user --scope -p MemoryMax=8G -- blender -b a.blend")
  refused("bash -c 'cd /tmp && emulator -avd x -no-window'")
  refused("sh -c \"nice -n 5 Xvfb :9\"")
  refused("x=$(xvfb-run echo hi)")
  refused("nice -n 10 chromium --headless=new about:blank")
  allowed("timeout 30 adb devices")
  const [first] = commands("A=1 B=2 timeout -s KILL 5 /usr/bin/emulator -avd w")
  assert.equal(first.name, "emulator")
  assert.deepEqual(first.env, { A: "1", B: "2" })
})

test("adb is noticed also through a variable", () => {
  assert.ok(namesAdb('A="adb -s emulator-5554"; $A shell input tap 1 2'))
  assert.ok(namesAdb("adb devices"))
  assert.ok(namesAdb("~/.local/bin/adb -s x shell screencap -p > a.png"))
  assert.ok(!namesAdb("cat adbook.txt"))
  assert.ok(!namesAdb("echo badb"))
})

test("an agent command is pointed at the agent screen; the user's own shells are not touched", async () => {
  const screen = () => ({ DISPLAY: AGENT_DISPLAY, XAUTHORITY: "/x/Xauthority" })
  const asked = []
  const ask = async (r) => { asked.push(r); return { ok: true, cards: ["device-1"] } }
  const agent = { command: "adb -s emulator-5554 shell input tap 1 2", env: { OPENCODE_SESSION_ID: "ses_abc12345", DISPLAY: ":0", XAUTHORITY: "/run/gdm", WAYLAND_DISPLAY: "wayland-0" } }
  const done = await before(agent, { screen, ask })
  assert.equal(agent.env.DISPLAY, AGENT_DISPLAY)
  assert.equal(agent.env.XAUTHORITY, "/x/Xauthority")
  assert.equal(agent.env.WAYLAND_DISPLAY, undefined)
  assert.deepEqual(asked, [{ op: "device", session: "ses_abc12345", command: agent.command }])
  assert.deepEqual(done.device, { ok: true, cards: ["device-1"] })

  const user = { command: "emulator -avd x -no-window", env: { DISPLAY: ":0" } }
  assert.deepEqual(await before(user, { screen, ask }), { touched: false })
  assert.equal(user.env.DISPLAY, ":0")

  await assert.rejects(before({ command: "xvfb-run x", env: { OPENCODE_SESSION_ID: "ses_abc12345" } }, { screen, ask }), /Out of sight/)

  const noScreen = { command: "gimp a.png", env: { OPENCODE_SESSION_ID: "ses_abc12345", DISPLAY: ":0" } }
  await before(noScreen, { screen: () => null, ask })
  assert.equal(noScreen.env.DISPLAY, ":0")             // without the agent screen a window still shows, on the desktop
})

test("the agent's shell tool call is refused before it runs; other tools and plain commands pass", () => {
  assert.throws(() => toolBefore({ tool: "bash", sessionID: "ses_abc12345", input: { command: "emulator -avd x -no-window" } }), /Out of sight/)
  assert.throws(() => toolBefore({ tool: "shell", input: { command: "xvfb-run python3 a.py" } }), /Out of sight/)
  assert.equal(toolBefore({ tool: "bash", input: { command: "adb devices" } }), undefined)
  assert.equal(toolBefore({ tool: "read", input: { command: "xvfb-run x" } }), undefined)
  assert.equal(toolBefore({ tool: "bash", input: {} }), undefined)
})

test("setup registers both hooks and gives them back", async () => {
  const registered = [], disposed = []
  const hook = (domain) => async (name, callback) => {
    registered.push(`${domain}:${name}`)
    return { dispose: async () => disposed.push(`${domain}:${name}`) }
  }
  const dispose = await plugin.setup({ tool: { hook: hook("tool") }, shell: { hook: hook("shell") } })
  assert.deepEqual(registered, ["tool:execute.before", "shell:create.before"])
  await dispose()
  assert.deepEqual(disposed.sort(), ["shell:create.before", "tool:execute.before"])
  assert.equal(plugin.id, "in-sight")
})

test("a here-document's body is data; what an unquoted one substitutes runs (Codex on #69)", () => {
  allowed("cat <<'EOF' > notes.md\nchromium --headless https://x.org\nXvfb :99\nEOF")
  allowed("cat <<-EOF > notes.md\n\tgoogle-chrome --headless\n\tEOF\necho done")
  allowed("python3 - <<'PY'\nprint('blender -b a.blend')\nPY")
  refused("cat <<'EOF' > notes.md\nchromium --headless\nEOF\nxvfb-run python3 a.py")
  refused("cat <<EOF > out.txt\n$(xvfb-run echo hi)\nEOF")
  allowed("cat <<'EOF' > out.txt\n$(xvfb-run echo hi)\nEOF")
  allowed("grep -c x <<< 'chromium --headless'")
})

test("a substitution inside double quotes runs and is looked at; single quotes are text (Codex on #69)", () => {
  refused('x="$(xvfb-run echo hi)"')
  refused('echo "now: $(google-chrome --headless --dump-dom https://x.org)"')
  refused('echo "`Xvfb :9`"')
  refused('y="$(echo "$(blender -b a.blend)")"')
  allowed('echo "$(date)"')
  allowed("echo '$(xvfb-run echo hi)'")
  allowed('echo "price: \\$(xvfb-run) is text"')
})

test("what follows a shell keyword is a command too (Codex on #69)", () => {
  refused("if true; then chromium --headless about:blank; fi")
  refused("for n in 1 2; do xvfb-run echo $n; done")
  refused("while true; do Xvfb :9; done")
  refused("if ! blender -b a.blend; then echo no; fi")
  refused("{ xvfb-run a; }")
  refused("case $x in a) Xvfb :1 ;; esac")
  allowed("for f in *.blend; do echo $f; done")
  allowed("if [ -e a ]; then echo headless; fi")
})

test("a command string after combined shell options is looked at too (Codex on #69)", () => {
  refused("bash -lc 'chromium --headless about:blank'")
  refused("sh -ec \"xvfb-run python3 a.py\"")
  refused("bash -xec 'blender -b a.blend'")
  allowed("bash -lc 'echo hi'")
  allowed("bash --login script.sh")
})
