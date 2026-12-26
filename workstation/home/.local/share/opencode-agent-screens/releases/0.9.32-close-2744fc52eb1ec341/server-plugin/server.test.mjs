import assert from "node:assert/strict"
import test from "node:test"
import plugin, { AGENT_DISPLAY, before, commands, desktopAfter, desktopBefore, desktopOpen, followTurns, gapplicationServices, namesAdb, outOfSight, shimFolder, shimTable, toDesktop, toolAfter, toolBefore, unseenNote } from "./server.js"
import { spawnSync } from "node:child_process"
import { chmodSync, existsSync, mkdtempSync, mkdirSync, readdirSync, writeFileSync } from "node:fs"
import os from "node:os"
import path from "node:path"

/** Every command a test here expects refused, for the last test: a refusal holds in whatever form a variable gives it. */
const everRefused = new Set()
const refused = (cmd) => { everRefused.add(cmd); assert.match(outOfSight(cmd) ?? "", /^Out of sight: /, cmd) }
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
    "google-chrome --user-data-dir=/tmp/p https://example.com",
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

  // Without the agent screen a window fails, saying so, rather than showing on the user's desktop as no card (2026-11-30).
  const noScreen = { command: "gimp a.png", env: { OPENCODE_SESSION_ID: "ses_abc12345", DISPLAY: ":0", XAUTHORITY: "/run/gdm", WAYLAND_DISPLAY: "wayland-0" } }
  const result = await before(noScreen, { screen: () => null, ask })
  assert.equal(result.screen, false)
  assert.equal(noScreen.env.DISPLAY, undefined)
  assert.equal(noScreen.env.XAUTHORITY, undefined)
  assert.equal(noScreen.env.WAYLAND_DISPLAY, undefined)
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
  assert.deepEqual(registered, ["tool:execute.before", "tool:execute.after", "shell:create.before"])
  await dispose()
  assert.deepEqual(disposed.sort(), ["shell:create.before", "tool:execute.after", "tool:execute.before"])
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

const toUser = (cmd) => { everRefused.add(cmd); assert.match(toDesktop(cmd) ?? "", /^Out of sight: .*user's own desktop/s, cmd) }
const notToUser = (cmd) => assert.equal(toDesktop(cmd), null, cmd)

test("what hands its window to the user's own desktop is refused (2026-11-30: gnome-terminal opened on :0 with no card)", () => {
  // The case that happened: DISPLAY pointed at the agent screen, the window still came up on the user's desktop.
  const why = toDesktop(`gnome-terminal --title "agy" -- bash -lc 'agy --conversation 7f2e'`)
  assert.match(why, /gnome-terminal/)
  assert.match(why, /panel tool's open with terminal:true/)
  assert.match(why, /desktop_act/)
  for (const cmd of [
    "xdg-open ~/下载/a.pdf",
    "gio open .",
    "gio launch /usr/share/applications/org.gnome.Nautilus.desktop",
    "gtk-launch org.gnome.Nautilus",
    "nautilus ~/下载",
    "nohup code ~/projects/x &",
    "setsid evince a.pdf",
    "google-chrome https://example.com",
    "chromium http://localhost:3000",
    "firefox https://x.org",
    "firefox -P agent https://x.org",
    "kgx",
    "bash -lc 'xdg-open http://localhost:5173'",
    "systemd-run --user gimp a.png",
    "systemd-run --user --unit=x -p MemoryMax=1G blender scene.blend",
    "systemd-run --user --wait kitty",
  ]) toUser(cmd)
})

test("the desktop's own settings are changed only where the user sees it", () => {
  for (const cmd of [
    "gsettings set org.gnome.desktop.session idle-delay 300",
    "gsettings reset org.gnome.desktop.interface text-scaling-factor",
    "dconf write /org/gnome/desktop/interface/color-scheme \"'prefer-dark'\"",
    "dconf load / < backup.ini",
    "gnome-extensions disable ding@rastersoft.com",
    "gdbus call --session --dest org.gnome.Shell --object-path /org/gnome/Shell --method org.gnome.Shell.Eval 'x'",
    "busctl --user call org.gnome.Shell /org/gnome/Shell org.gnome.Shell Eval s x",
    "dbus-send --session --dest=org.gnome.ScreenSaver /org/gnome/ScreenSaver org.gnome.ScreenSaver.SetActive boolean:true",
  ]) toUser(cmd)
  const why = toDesktop("gsettings set org.gnome.desktop.session idle-delay 300")
  assert.match(why, /desktop_look, then desktop_act/)
})

test("reading the desktop, separate copies and service jobs stay allowed", () => {
  for (const cmd of [
    "gsettings get org.gnome.desktop.session idle-delay",
    "gsettings list-recursively org.gnome.desktop.interface",
    "dconf read /org/gnome/desktop/interface/color-scheme",
    "dconf dump /org/gnome/",
    "gnome-extensions list",
    "gdbus introspect --session --dest org.gnome.Shell --object-path /org/gnome/Shell",
    "code --version",
    "code --list-extensions",
    "google-chrome --version",
    "google-chrome --user-data-dir=/tmp/x https://example.com",
    "firefox --profile /tmp/p --no-remote https://x.org",
    "systemd-run --user --scope -q -p MemoryMax=8G -- gimp a.png",
    "systemd-run --user --scope -p MemoryMax=8G bun test",
    `systemd-run --user --wait -E DISPLAY=${AGENT_DISPLAY} -p MemoryMax=8G bun run build`,
    "systemctl --user status opencode",
    "grep -rn xdg-open src/",
    "echo gnome-terminal",
    "gimp a.png",
    "blender scene.blend",
  ]) notToUser(cmd)
})

test("the shell tool's own refusal names the desktop way too", () => {
  assert.throws(() => toolBefore({ tool: "bash", input: { command: "xdg-open http://localhost:3000" } }), /web_open|panel tool's open/)
  assert.throws(() => toolBefore({ tool: "bash", input: { command: "gsettings set org.gnome.desktop.session idle-delay 300" } }), /desktop_act/)
})

test("review 2026-11-30: the ways around the desktop refusal are refused too", () => {
  for (const cmd of [
    // under the user's service manager, any program (not only a known windowed one) gets their display and session bus
    "systemd-run --user python3 app.py",
    "systemd-run --user xclock",
    "systemd-run --user --wait -p MemoryMax=8G bun run build",
    "systemd-run --user -E DISPLAY=:0 xclock",
    // a sandboxed app and a unique application are started with the user's session
    "flatpak run org.gnome.Calculator",
    "flatpak --user run --branch=stable org.gnome.Clocks",
    "gapplication launch org.gnome.clocks",
    "gapplication action org.gnome.Nautilus new-window",
    // D-Bus calls to programs on the user's desktop; -e is --session, dbus-send's own bus is the session bus
    "gdbus call --session --dest org.freedesktop.FileManager1 --object-path /org/freedesktop/FileManager1 --method org.freedesktop.FileManager1.ShowFolders \"['file:///tmp']\" ''",
    "busctl --user call org.freedesktop.FileManager1 /org/freedesktop/FileManager1 org.freedesktop.FileManager1 ShowFolders ass 1 file:///tmp ''",
    "gdbus call -e --dest org.gnome.Shell --object-path /org/gnome/Shell --method org.gnome.Shell.Eval x",
    "dbus-send --dest=org.gnome.Shell /org/gnome/Shell org.gnome.Shell.Eval string:x",
    "qdbus org.kde.konsole /Windows/1 newSession",
    // options before the subcommand, eval, Python's webbrowser
    "gsettings --schemadir ~/.local/share/glib-2.0/schemas set org.gnome.desktop.session idle-delay 0",
    "eval xdg-open x",
    "eval 'gsettings set org.gnome.desktop.session idle-delay 0'",
    "python3 -m webbrowser https://example.com",
    "python3 -mwebbrowser https://example.com",
    "python3 -c 'import webbrowser; webbrowser.open(\"https://x.org\")'",
    // unique GApplications beyond the first list
    "gnome-clocks",
    "yelp help:gnome-help",
    "codium ~/projects/x",
    "cursor .",
  ]) toUser(cmd)
  assert.match(toDesktop("systemd-run --user xclock"), /add --scope/)
  assert.match(toDesktop("flatpak run org.gnome.Calculator"), /panel tool's open/)
})

test("review 2026-11-30: what opens no window and changes nothing of the user's is not refused", () => {
  for (const cmd of [
    "command -v xdg-open",
    "command -V gnome-terminal",
    "command -pv code",
    "if command -v xdg-open >/dev/null; then echo yes; fi",
    "gnome-terminal --version",
    "gnome-terminal --help",
    "xdg-open --version",
    "nautilus --version",
    "gnome-clocks --help",
    "code -v",
    "code --status",
    "code -s",
    "codium --version",
    "codium --list-extensions",
    "cursor --install-extension ms-python.python",
    "dconf compile out.db ./keyfiles",
    "GSETTINGS_BACKEND=memory gsettings set org.gnome.desktop.session idle-delay 0",
    "env GSETTINGS_BACKEND=keyfile gsettings set org.gnome.desktop.session idle-delay 0",
    "gsettings --schemadir ./schemas get org.example.app key",
    "dbus-send --system --dest=org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.DBus.Peer.Ping",
    "gdbus call --system --dest org.freedesktop.login1 --object-path /org/freedesktop/login1 --method org.freedesktop.login1.Manager.ListSessions",
    "busctl call org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager ListSessions",
    "flatpak list",
    "gapplication list-apps",
    "python3 -m http.server 8000",
    "eval \"$(ssh-agent -s)\"",
    `systemd-run --user -E DISPLAY=${AGENT_DISPLAY} xclock`,
    `systemd-run --user --setenv=DISPLAY=${AGENT_DISPLAY} python3 app.py`,
  ]) notToUser(cmd)
})

test("review 2026-11-30: unique applications the session bus starts are found from its service files", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-"))
  mkdirSync(path.join(dir, "services"))
  writeFileSync(path.join(dir, "services", "org.example.Clock.service"), "[D-BUS Service]\nName=org.example.Clock\nExec=/usr/bin/example-clock --gapplication-service\n")
  writeFileSync(path.join(dir, "services", "org.example.Daemon.service"), "[D-BUS Service]\nName=org.example.Daemon\nExec=/usr/libexec/example-daemon\n")
  assert.deepEqual([...gapplicationServices([path.join(dir, "services"), path.join(dir, "missing")])], ["example-clock"])
})

test("Codex on #73: a command's own environment does not carry over to the next command", () => {
  for (const cmd of [
    "env GSETTINGS_BACKEND=memory true; gsettings set org.gnome.desktop.interface clock-show-seconds true",
    "GSETTINGS_BACKEND=memory true && gsettings set org.gnome.desktop.interface clock-show-seconds true",
  ])
    assert.ok(toDesktop(cmd), cmd)
  for (const cmd of [
    "export GSETTINGS_BACKEND=memory; gsettings set org.gnome.desktop.interface clock-show-seconds true",
    "GSETTINGS_BACKEND=memory gsettings set org.gnome.desktop.interface clock-show-seconds true",
  ])
    assert.equal(toDesktop(cmd), null, cmd)
  // review 2026-12-01: a bare assignment is the shell's own, no child sees it
  assert.ok(toDesktop("GSETTINGS_BACKEND=memory; gsettings set org.gnome.desktop.interface clock-show-seconds true"))
})

test("review 2026-12-01: only a settings backend gsettings really uses, reaching it, spares the user's dconf", () => {
  const set = "gsettings set org.gnome.desktop.interface clock-show-seconds true"
  for (const cmd of [
    `GSETTINGS_BACKEND=memory; ${set}`,                                   // a shell variable, not exported
    `(export GSETTINGS_BACKEND=memory); ${set}`,                         // exported in a subshell that has ended
    `bash -c 'export GSETTINGS_BACKEND=memory'; ${set}`,                 // exported in a child shell
    `export GSETTINGS_BACKEND=memory; unset GSETTINGS_BACKEND; ${set}`,
    `export GSETTINGS_BACKEND=memory; export -n GSETTINGS_BACKEND; ${set}`,
    `export GSETTINGS_BACKEND=memory | cat; ${set}`,                     // a pipeline's part runs in a subshell
    `export GSETTINGS_BACKEND=memory & ${set}`,                          // so does a background job
    `export GSETTINGS_BACKEND=memory; env -u GSETTINGS_BACKEND ${set}`,
    `GSETTINGS_BACKEND= ${set}`,                                         // empty or unknown: GIO falls back to dconf
    `GSETTINGS_BACKEND=nonexistent ${set}`,
    `export GSETTINGS_BACKEND=dconf; ${set}`,
    `export GSETTINGS_BACKEND=$(echo memory); ${set}`,
    `true || export GSETTINGS_BACKEND=memory; ${set}`,                 // may not have run
    `export GSETTINGS_BACKEND=memory; false && unset GSETTINGS_BACKEND; ${set}`,
  ]) assert.ok(toDesktop(cmd), cmd)
  for (const cmd of [
    `export GSETTINGS_BACKEND=memory; ${set}`,
    `GSETTINGS_BACKEND=memory ${set}`,
    `env GSETTINGS_BACKEND=keyfile ${set}`,
    `GSETTINGS_BACKEND=null ${set}`,
    `declare -x GSETTINGS_BACKEND=memory; ${set}`,
    `GSETTINGS_BACKEND=keyfile; export GSETTINGS_BACKEND; ${set}`,
    `export GSETTINGS_BACKEND=memory && ${set}`,
    `{ export GSETTINGS_BACKEND=memory; }; ${set}`,
  ]) assert.equal(toDesktop(cmd), null, cmd)
  // the fields the decision is made from
  const [inner] = commands("(export X=1)")
  assert.ok(inner.depth > 0)
  assert.deepEqual(commands("export X=1")[0].exported, { X: "1" })
})

test("review 2026-12-01: a terminal's or opener's answer counts only for its own options", () => {
  for (const cmd of [
    "gnome-terminal -- htop --version",
    "kgx -- vim -h",
    "gnome-terminal -x vim --help",
    "xfce4-terminal -e 'vim --version'",
    "tilix --command=htop --version",
    "konsole -e htop --help",
  ]) assert.ok(toDesktop(cmd), cmd)
  for (const cmd of ["gnome-terminal --version", "gnome-terminal --help", "kgx --version", "xdg-open --version"])
    assert.equal(toDesktop(cmd), null, cmd)
})

test("review 2026-12-01: under systemd-run --user the last DISPLAY setting is the one the program gets", () => {
  for (const cmd of [
    `systemd-run --user -E DISPLAY=${AGENT_DISPLAY} -E DISPLAY=:0 xterm`,
    `systemd-run --user --setenv=DISPLAY=${AGENT_DISPLAY} --setenv DISPLAY=:0 xterm`,
    `systemd-run --user -EDISPLAY=${AGENT_DISPLAY} -E DISPLAY=:1 xterm`,
  ]) assert.ok(toDesktop(cmd), cmd)
  for (const cmd of [
    `systemd-run --user -E DISPLAY=:0 -E DISPLAY=${AGENT_DISPLAY} xterm`,
    `systemd-run --user -E DISPLAY=:0 --setenv=DISPLAY=${AGENT_DISPLAY} xterm`,
  ]) assert.equal(toDesktop(cmd), null, cmd)
})

test("review 2026-12-01: python's -m after other one-letter options still runs webbrowser", () => {
  for (const cmd of [
    "python3 -Im webbrowser https://example.com",
    "python3 -Imwebbrowser https://example.com",
    "python3 -I -m webbrowser https://example.com",
    "python3 -BIm webbrowser https://example.com",
  ]) assert.ok(toDesktop(cmd), cmd)
  for (const cmd of ["python3 -Im http.server 8000", "python3 -m json.tool x.json"])
    assert.equal(toDesktop(cmd), null, cmd)
})

test("review 2026-12-01: reading the desktop's D-Bus names is no change of the desktop", () => {
  for (const cmd of [
    "qdbus org.gnome.Shell",
    "qdbus org.gnome.Shell /org/gnome/Shell",
    "qdbus",
    "dbus-send --print-reply --dest=org.gnome.Shell /org/gnome/Shell org.freedesktop.DBus.Introspectable.Introspect",
    "dbus-send --print-reply --dest=org.gnome.Shell /org/gnome/Shell org.freedesktop.DBus.Properties.Get string:org.gnome.Shell string:ShellVersion",
    "dbus-send --print-reply --dest=org.gnome.Shell /org/gnome/Shell org.freedesktop.DBus.Properties.GetAll string:org.gnome.Shell",
    "dbus-send --print-reply --dest=org.gnome.Shell /org/gnome/Shell org.freedesktop.DBus.Peer.Ping",
    "qdbus org.gnome.Shell /org/gnome/Shell org.freedesktop.DBus.Introspectable.Introspect",
    "gdbus call --session --dest org.gnome.Shell --object-path /org/gnome/Shell --method org.freedesktop.DBus.Properties.Get org.gnome.Shell ShellVersion",
    "busctl --user call org.gnome.Shell /org/gnome/Shell org.freedesktop.DBus.Properties Get ss org.gnome.Shell ShellVersion",
  ]) assert.equal(toDesktop(cmd), null, cmd)
  for (const cmd of [
    "dbus-send --print-reply --dest=org.gnome.Shell /org/gnome/Shell org.gnome.Shell.Eval string:x",
    "dbus-send --print-reply --dest=org.gnome.Shell /org/gnome/Shell org.freedesktop.DBus.Properties.Set string:org.gnome.Shell string:OverviewActive variant:boolean:true",
    "qdbus org.gnome.Shell /org/gnome/Shell org.gnome.Shell.Eval x",
    "qdbus org.gnome.Shell /org/gnome/Shell OverviewActive true",            // qdbus sets a property by its bare name
    "qdbus org.kde.konsole /Windows/1 newSession",
    "gdbus call --session --dest org.gnome.Shell --object-path /org/gnome/Shell --method org.freedesktop.DBus.Properties.Set org.gnome.Shell OverviewActive '<true>'",
    "busctl --user call org.gnome.Shell /org/gnome/Shell org.freedesktop.DBus.Properties Set ssv org.gnome.Shell OverviewActive b true",
  ]) assert.ok(toDesktop(cmd), cmd)
})

test("review 2026-12-01 (round 3): each subshell and child shell has its own copy of the variables; eval runs in the shell", () => {
  const set = "gsettings set org.gnome.desktop.interface color-scheme prefer-dark"
  for (const cmd of [
    `export GSETTINGS_BACKEND=memory; (unset GSETTINGS_BACKEND; ${set})`,
    `export GSETTINGS_BACKEND=memory; bash -c 'unset GSETTINGS_BACKEND; ${set}'`,
    `export GSETTINGS_BACKEND=memory; eval unset GSETTINGS_BACKEND; ${set}`,
    `export GSETTINGS_BACKEND=memory; (GSETTINGS_BACKEND=dconf; ${set})`,
    `export GSETTINGS_BACKEND=memory; (unset GSETTINGS_BACKEND); (export GSETTINGS_BACKEND=dconf; ${set})`,
    `(export GSETTINGS_BACKEND=memory); (${set})`,                                 // a sibling subshell starts from the parent
    `export GSETTINGS_BACKEND=memory; echo "$(unset GSETTINGS_BACKEND; ${set})"`,
  ]) assert.ok(toDesktop(cmd), cmd)
  for (const cmd of [
    `(export GSETTINGS_BACKEND=memory; ${set})`,
    `bash -c 'export GSETTINGS_BACKEND=memory; ${set}'`,
    `eval export GSETTINGS_BACKEND=memory; ${set}`,
    `export GSETTINGS_BACKEND=memory; (${set})`,                                    // a subshell starts from a copy
    `export GSETTINGS_BACKEND=memory; bash -c '${set}'`,
    `export GSETTINGS_BACKEND=memory; (unset GSETTINGS_BACKEND); ${set}`,           // the unset ended with its subshell
  ]) assert.equal(toDesktop(cmd), null, cmd)
})

test("review 2026-12-01 (round 3): what a body that may never run exports does not carry over", () => {
  const set = "gsettings set org.gnome.desktop.interface color-scheme prefer-dark"
  for (const cmd of [
    `if false; then export GSETTINGS_BACKEND=memory; fi; ${set}`,
    `if false; then true; else export GSETTINGS_BACKEND=memory; fi; ${set}`,
    `if false; then true; elif false; then export GSETTINGS_BACKEND=memory; fi; ${set}`,
    `if true; then export GSETTINGS_BACKEND=memory; else ${set}; fi`,               // the other branch never saw it
    `while false; do export GSETTINGS_BACKEND=memory; done; ${set}`,
    `until true; do export GSETTINGS_BACKEND=memory; done; ${set}`,
    `for x in; do export GSETTINGS_BACKEND=memory; done; ${set}`,
    `for ((i=0;i<0;i++)); do export GSETTINGS_BACKEND=memory; done; ${set}`,
    `case y in x) export GSETTINGS_BACKEND=memory;; esac; ${set}`,
    `f() { export GSETTINGS_BACKEND=memory; }; ${set}`,
    `function f { export GSETTINGS_BACKEND=memory; }; ${set}`,
    `false && { true; export GSETTINGS_BACKEND=memory; }; ${set}`,
    `true || { export GSETTINGS_BACKEND=memory; }; ${set}`,
    `( case x in x) export GSETTINGS_BACKEND=memory;; esac ); ${set}`,              // the arm's ) closes no subshell
    `export GSETTINGS_BACKEND=memory; if true; then unset GSETTINGS_BACKEND; fi; ${set}`,
  ]) assert.ok(toDesktop(cmd), cmd)
  for (const cmd of [
    `if true; then export GSETTINGS_BACKEND=memory; ${set}; fi`,                    // inside the body it ran
    `export GSETTINGS_BACKEND=memory; if true; then ${set}; fi`,
    `export GSETTINGS_BACKEND=memory; while false; do true; done; ${set}`,
    `case x in x) export GSETTINGS_BACKEND=memory; ${set};; esac`,
    `{ export GSETTINGS_BACKEND=memory; }; ${set}`,
    `export GSETTINGS_BACKEND=memory; f() { true; }; ${set}`,
  ]) assert.equal(toDesktop(cmd), null, cmd)
  // a case arm inside a subshell is still inside it: what follows the subshell is the shell's own again
  assert.equal(toDesktop(`( case x in x) true;; esac; export GSETTINGS_BACKEND=memory ); export GSETTINGS_BACKEND=memory; ${set}`), null)
  assert.ok(toDesktop(`export GSETTINGS_BACKEND=memory; ( case x in x) true;; esac; unset GSETTINGS_BACKEND; ${set} )`))
  // what the rewrite must keep: a piped group is a subshell, a loop's list and a case's word still run, bodies are looked at
  assert.ok(toDesktop(`{ export GSETTINGS_BACKEND=memory; } | cat; ${set}`))
  assert.ok(toDesktop(`for f in $(${set}); do :; done`))
  assert.ok(toDesktop("case $(dconf write /a 1) in *) ;; esac"))
  assert.ok(toDesktop(`f() { ${set}; }`))
  assert.equal(toDesktop(`x=(1 2); export GSETTINGS_BACKEND=memory; ${set}`), null)
})

test("review 2026-12-01 (round 3): env -uNAME, declare +x, xargs, the last --method and a terminal's option values", () => {
  const set = "gsettings set org.gnome.desktop.interface color-scheme prefer-dark"
  for (const cmd of [
    `export GSETTINGS_BACKEND=memory; env -uGSETTINGS_BACKEND ${set}`,
    `export GSETTINGS_BACKEND=memory; declare +x GSETTINGS_BACKEND; ${set}`,
    `export GSETTINGS_BACKEND=memory; typeset +x GSETTINGS_BACKEND; ${set}`,
    "echo set org.gnome.desktop.interface color-scheme prefer-dark | xargs gsettings",
    "echo write /org/gnome/desktop/interface/color-scheme \"'prefer-dark'\" | xargs dconf",
    "echo call --session --dest org.gnome.Shell --object-path /org/gnome/Shell --method org.gnome.Shell.Eval x | xargs gdbus",
    "echo --user call org.gnome.Shell /org/gnome/Shell org.gnome.Shell Eval s x | xargs busctl",
    "echo --dest=org.gnome.Shell /org/gnome/Shell org.gnome.Shell.Eval string:x | xargs dbus-send",
    "echo org.gnome.Shell /org/gnome/Shell org.gnome.Shell.Eval x | xargs qdbus",
    "gdbus call --session --dest org.gnome.Shell --object-path /org/gnome/Shell --method org.freedesktop.DBus.Properties.Get --method org.gnome.Shell.Eval x",
    "gdbus call --session --dest org.gnome.Shell --object-path /org/gnome/Shell -m org.freedesktop.DBus.Peer.Ping -m org.gnome.Shell.Eval x",
    "gnome-terminal --title --version",
    "gnome-terminal -t --version",
    "gnome-terminal --working-directory --version",
    "gnome-terminal --profile --version",
    "tilix -w --version",
  ]) assert.ok(toDesktop(cmd), cmd)
  for (const cmd of [
    "echo org.gnome.desktop.interface | xargs gsettings list-keys",
    "gdbus call --session --dest org.gnome.Shell --object-path /org/gnome/Shell --method org.gnome.Shell.Eval --method org.freedesktop.DBus.Properties.Get org.gnome.Shell ShellVersion",
    "gnome-terminal --title x --version",
  ]) assert.equal(toDesktop(cmd), null, cmd)
  assert.deepEqual(commands("env -uX true")[0].unset, ["X"])
})

test("review 2026-12-01 (round 4): a quoted or escaped word is no reserved word; a construct that never closes is read again", () => {
  for (const cmd of [
    `"case" in; xdg-open https://example.com`,
    `'case' x in; xdg-open https://example.com`,
    `"for"; xdg-open https://example.com`,
    `\\for x; xdg-open https://example.com`,
    `\\function; xdg-open https://example.com`,
    `"select" x; xdg-open https://example.com`,
    "function; xdg-open https://example.com",
    "for x in a b; { xdg-open $x; }",
    "for x in a b\n{ xdg-open $x; }",
    "for x do xdg-open $x; done",
    `case x in "esac") ;; esac; xdg-open https://example.com`,
    `for x in a "do" b; do xdg-open $x; done`,
    "((((true; xdg-open https://example.com",
    "((xdg-open https://example.com \"))\" ) )",
    "(( $(xdg-open https://example.com) ))",
  ]) refused(cmd)
  for (const cmd of [
    "for x in a b; { echo $x; }",
    "for x do echo $x; done",
    `echo "case" in`,
    `case "$1" in "esac") echo;; esac`,
    "code=$?; (( code == 0 )) && echo ok",
    "for ((code = 0; code < 3; code++)); do echo $code; done",
    "echo $(( code + 1 ))",
  ]) allowed(cmd)
  // a for's { … } body may not run: what it exports does not carry over
  assert.ok(toDesktop("for x in a; { export GSETTINGS_BACKEND=memory; }; gsettings set org.gnome.desktop.interface color-scheme prefer-dark"))
})

test("review 2026-12-01 (round 4): a substitution in the middle of a command is one of its words, and its commands are their own", () => {
  for (const cmd of [
    "grep -rn $(git rev-parse HEAD) code",
    "echo $(pwd) code",
    "cp $(ls *.pdf) evince/",
    "echo `pwd` code",
    "tar czf $(date +%F).tgz code",
    "echo $(echo $(echo code)) nautilus",
    "x=$(( 1 + 2 )); echo $x code",
    "for x in $(command -v code); do echo $x; done",
    "case $(cat f) in a) ;; esac",
    "diff <(sort a) <(sort b) && echo code",
    "make 2>&1 | tee $(date).log",
    "echo $(pwd)/code",
  ]) allowed(cmd)
  for (const cmd of [
    "gdbus call --session --dest $(echo org.gnome.Shell) --object-path /org/gnome/Shell --method org.gnome.Shell.Extensions.EnableExtension x",
    "dbus-send --session --dest=$(echo org.gnome.Shell) /org/gnome/Shell org.gnome.Shell.Eval string:x",
    "echo $(xdg-open https://example.com) done",
    "x=$(xdg-open https://example.com)",
    "echo a`xdg-open https://example.com`b",
    "cat <(xdg-open https://example.com)",
    "cat < $(xdg-open https://example.com)",
    "for x in $(xdg-open https://example.com); do :; done",
    "case x in $(xdg-open https://example.com)) ;; esac",
    "echo $(xdg-open https://example.com",
  ]) refused(cmd)
  const [inner, outer] = commands("echo $(pwd) code")
  assert.deepEqual([inner.name, outer.name, outer.argv.length], ["pwd", "echo", 3])
})

test("review 2026-12-01 (round 4): GSETTINGS_BACKEND set in a way not followed, or a script sourced, ends the memory backend's exemption", () => {
  const set = "gsettings set org.gnome.desktop.interface color-scheme prefer-dark"
  for (const change of [
    "GSETTINGS_BACKEND+=x",
    "read GSETTINGS_BACKEND <<< dconf",
    "printf -v GSETTINGS_BACKEND dconf",
    ": ${GSETTINGS_BACKEND:=x}",
    "let GSETTINGS_BACKEND=1",
    "(( GSETTINGS_BACKEND=1 ))",
    "echo $(( GSETTINGS_BACKEND=1 ))",
    "source ./env.sh",
    ". ./env.sh",
    "mapfile GSETTINGS_BACKEND < f",
    "readarray -t GSETTINGS_BACKEND < f",
    "export GSETTINGS_BACKEND+=x",
  ]) assert.ok(toDesktop(`export GSETTINGS_BACKEND=memory; ${change}; ${set}`), change)
  assert.ok(toDesktop(`export GSETTINGS_BACKEND=memory; for GSETTINGS_BACKEND in dconf; do ${set}; done`))
  assert.ok(toDesktop(`export GSETTINGS_BACKEND=memory; while read GSETTINGS_BACKEND; do ${set}; done < f`))
  // the forms it follows still count
  for (const cmd of [
    `export GSETTINGS_BACKEND=memory; ${set}`,
    `GSETTINGS_BACKEND=memory ${set}`,
    `env GSETTINGS_BACKEND=keyfile ${set}`,
    `export GSETTINGS_BACKEND=memory; (unset GSETTINGS_BACKEND); ${set}`,
    `export GSETTINGS_BACKEND=memory; for i in 1 2; do ${set}; done`,
  ]) assert.equal(toDesktop(cmd), null, cmd)
})

test("review 2026-12-01 (round 4): launches hidden in find -exec, exec -a, brace expansion and a substituted command name", () => {
  const set = "gsettings set org.gnome.desktop.interface color-scheme prefer-dark"
  for (const cmd of [
    "find . -exec xdg-open https://example.com \;",
    "find . -execdir xdg-open {} +",
    "find . -ok xdg-open {} ';'",
    "find . -okdir sudo code {} \;",
    `find . -maxdepth 0 -exec ${set} \;`,
    "exec -a foo xdg-open https://example.com",
    "{xdg-open,https://example.com}",
    "x{dg-open,} https://example.com",
    "sudo {code,.}",
    "$(command -v xdg-open) https://example.com",
    "`which xdg-open` https://example.com",
    "sudo $(which gsettings) set org.gnome.desktop.interface color-scheme prefer-dark",
    "$(echo a)$(echo xdg-open) https://example.com",
    `"$(command -v xdg-open)" https://example.com`,
  ]) refused(cmd)
  for (const cmd of [
    "find . -name '*.ts' -exec grep -l foo {} +",
    "find . -exec rm {} \;",
    "exec -a foo ls",
    "echo {a,b} {xdg-open,code}",
    "ls {src,test}/",
    "$(command -v ls) -la",
    "echo ${HOME} {}",
  ]) allowed(cmd)
})

test("review 2026-12-01 (round 4): a long command is read in linear time", () => {
  const exports = (n) => Array.from({ length: n }, (_, i) => `export V${i}=1`).join("; ")
  const timed = (cmd) => { const t0 = performance.now(); outOfSight(cmd); return performance.now() - t0 }
  for (const cmd of [
    exports(4000) + "; " + "true && ".repeat(4000) + "true",           // 95 KB: 12 s before
    exports(4000) + "; " + "(true); ".repeat(4000),
    "(".repeat(20000) + "true;".repeat(16000),                          // 100 KB of subshells
    "if true; then ".repeat(7000) + "true" + "; fi".repeat(7000),
    "echo " + "$(".repeat(25000) + "x" + ")".repeat(25000),
    "for x; ".repeat(14000),
    "{a,b}".repeat(20000),
    "find -exec ".repeat(9000),
    "echo " + "$(( a ".repeat(12000) + " ))".repeat(12000),
  ]) {
    assert.ok(cmd.length >= 70000, String(cmd.length))
    const ms = timed(cmd)
    assert.ok(ms < 500, `${cmd.slice(0, 30)}…: ${Math.round(ms)} ms`)
  }
  // and still right at that length
  assert.ok(outOfSight(exports(4000) + "; " + "true && ".repeat(4000) + "xdg-open https://example.com"))
  assert.ok(outOfSight("(".repeat(12000) + "true;".repeat(12000) + "xdg-open https://example.com"))
})

test("review 2026-12-01 (round 5): brace expansion has one budget, and what it cannot read as a command's name is refused", () => {
  const timed = (cmd) => { const t0 = performance.now(); const why = outOfSight(cmd); return [performance.now() - t0, why] }
  // alternatives that expand to nothing: 90 characters took 3.8 s
  for (const k of [6, 8, 10]) {
    const [ms, why] = timed(("{" + ",".repeat(k - 1) + "}").repeat(8) + " x")
    assert.ok(ms < 200, `${k} alternatives x8: ${Math.round(ms)} ms`)
    assert.equal(why, null, "it expands to nothing, and x runs")
  }
  // more than can be read: refused at once, never spun on
  for (const cmd of ["{a,b,c,d,e,f,g,h,i,j}".repeat(8) + " x", "{a,b}".repeat(40) + "code .", "{1..100000}x", "x{a..z}{a..z}"]) {
    const [ms, why] = timed(cmd)
    assert.ok(ms < 200, `${cmd.slice(0, 20)}…: ${Math.round(ms)} ms`)
    assert.match(why ?? "", /^Out of sight: /, cmd)
  }
  // sequences, and more than eight groups
  for (const cmd of ["cod{e..e} .", "xdg-ope{n..n} https://example.com", "{,}".repeat(9) + "code .", "{,}".repeat(30) + "xdg-open https://example.com",
    "{c..c}ode .", "{x..w}dg-open https://example.com", "sudo {x..x}dg-open https://example.com"]) refused(cmd)
  for (const cmd of ["echo {1..3}", "{1..3}", "x{01..03}", "ls {a..c}de", "mkdir -p build/{debug,release}", "cp config{,.bak}"]) allowed(cmd)
})

test("review 2026-12-01 (round 5): a command's name glued from substitutions and text, or held by a variable, is read", () => {
  for (const cmd of [
    "$(echo xdg)-open https://example.com",
    "$(echo xdg-ope)n https://example.com",
    "`echo xdg`-open https://example.com",
    "\"$(echo xdg)\"-open https://example.com",
    "$(echo x)$(echo dg-open) https://example.com",
    "$(true)code .",
    "/usr/bin/$(echo xdg-open) https://example.com",
    "bash -c '$(echo xdg)-open https://example.com'",
    "c=xdg-open; $c https://example.com",
    "c=xdg-open; \"$c\" https://example.com",
    "p=xdg; ${p}-open https://example.com",
    "export c=code; sudo $c .",
    "c=$(command -v xdg-open); $c https://example.com",
    "c='xdg-open --new-window'; $c https://example.com",
    "c=xdg-open; d=c; ${!d} https://example.com",
    "for c in xdg-open; do $c https://example.com; done",
  ]) refused(cmd)
  for (const cmd of [
    "$(find . -name code -type d)/run.sh",
    "$(npm bin)/eslint .",
    "\"$(which python3)\" -m pytest -q",
    "$(echo a b)-open",
    "BIN=./build/app; $BIN --version",
    "cmd=ls; $cmd -la",
    "$EDITOR notes.txt",
    "run() { \"$@\"; }; run make",
    "$HOME/bin/tool x",
  ]) allowed(cmd)
})

test("review 2026-12-01 (round 5): GSETTINGS_BACKEND set by a computed name ends the exemption; read, or set on the command itself, it counts", () => {
  const set = "gsettings set org.gnome.desktop.interface color-scheme prefer-dark"
  for (const change of [
    "V=GSETTINGS_; read ${V}BACKEND <<< dconf",
    "V=GSETTINGS_; printf -v ${V}BACKEND dconf",
    "V=GSETTINGS_; printf -v\"${V}BACKEND\" dconf",
    "V=GSETTINGS_; unset ${V}BACKEND",
    "V=GSETTINGS_; eval \"${V}BACKEND=dconf\"",
    "V=GSETTINGS_; export ${V}BACKEND=dconf",
    "V=GSETTINGS_; declare -x ${V}BACKEND=dconf",
    "V=GSETTINGS_; let \"${V}BACKEND=1\"",
    "V=GSETTINGS_; mapfile ${V}BACKEND < f",
    "eval \"$(cat env.txt)\"",
  ]) assert.ok(toDesktop(`export GSETTINGS_BACKEND=memory; ${change}; ${set}`), change)
  for (const cmd of [
    `echo $GSETTINGS_BACKEND; GSETTINGS_BACKEND=memory ${set}`,
    `V=GSETTINGS_; read \${V}BACKEND <<< dconf; GSETTINGS_BACKEND=memory ${set}`,
    `V=GSETTINGS_; read \${V}BACKEND <<< dconf; env GSETTINGS_BACKEND=memory ${set}`,
    `echo "\${GSETTINGS_BACKEND:-unset}"; export GSETTINGS_BACKEND=memory; ${set}`,
    `export GSETTINGS_BACKEND=memory; export PATH=$PATH:/opt/x; ${set}`,
    `export GSETTINGS_BACKEND=memory; (read \${V}X <<< y); ${set}`,
    `read -r line <<< "$x"; export GSETTINGS_BACKEND=memory; ${set}`,
  ]) assert.equal(toDesktop(cmd), null, cmd)
})

test("review round 6: DISPLAY kept as it is, or a screen of the agent display, is no other screen", async () => {
  for (const cmd of [
    "export DISPLAY=${DISPLAY:-:0}",
    'export DISPLAY="${DISPLAY:-:0}"; xterm',
    "export DISPLAY=$DISPLAY",
    'DISPLAY="${DISPLAY}" xterm',
    "DISPLAY=${DISPLAY-:0} xclock",
    "DISPLAY=${DISPLAY:=:0} xclock",
    `DISPLAY=${AGENT_DISPLAY}.0 xterm`,
    `export DISPLAY=${AGENT_DISPLAY}.1; xclock`,
    `env DISPLAY=${AGENT_DISPLAY}.0 xterm`,
    "systemd-run --user -E DISPLAY=$DISPLAY xclock",
  ]) allowed(cmd)
  for (const cmd of [
    `DISPLAY=${AGENT_DISPLAY}0 xterm`,
    `DISPLAY=${AGENT_DISPLAY}.0.1 xterm`,
    "DISPLAY=${DISPLAY:+:0} xterm",
    "DISPLAY=${OTHER:-:0} xterm",
    "DISPLAY=$DISPLAY:0 xterm",
    "DISPLAY=${DISPLAY:-$X} xterm",
    "systemd-run --user -E DISPLAY=${DISPLAY:+:0} xclock",
  ]) refused(cmd)
  // Agent commands get DISPLAY only while the agent screen runs: then ${DISPLAY:-:0} is the agent screen; without it, DISPLAY
  // is taken away, and the default would be :0, the user's own desktop.
  const screen = () => ({ DISPLAY: AGENT_DISPLAY })
  const up = { command: "export DISPLAY=${DISPLAY:-:0}; xterm", env: { OPENCODE_SESSION_ID: "ses_abc12345", DISPLAY: ":0" } }
  assert.equal((await before(up, { screen, ask: async () => null })).screen, true)
  assert.equal(up.env.DISPLAY, AGENT_DISPLAY)
  for (const command of ["export DISPLAY=${DISPLAY:-:0}; xterm", "systemd-run --user -E DISPLAY=${DISPLAY:-:0} xclock"])
    await assert.rejects(before({ command, env: { OPENCODE_SESSION_ID: "ses_abc12345", DISPLAY: ":0" } }, { screen: () => null }), /DISPLAY|user's service manager/, command)
  assert.equal((await before({ command: "export DISPLAY=$DISPLAY; xterm", env: { OPENCODE_SESSION_ID: "ses_abc12345" } }, { screen: () => null })).screen, false)
})

test("review round 6: a project's own script named like a desktop program is no desktop program; an installed one is", () => {
  for (const cmd of [
    "./scripts/snapshot --all",
    "./slack --dry-run",
    "scripts/code-gen && tools/nautilus x",
    "../bin/steam-stats",
    "bin/discord --dry-run",
    "/home/someone/project/slack --dry-run",
    "/usr/bin/../../tmp/project/slack x",
    "echo $(./scripts/snapshot --list)",
  ]) allowed(cmd)
  for (const cmd of [
    "snapshot",
    "slack --dry-run",
    "/usr/bin/slack",
    "/usr/local/bin/nautilus .",
    "/snap/bin/slack",
    "/opt/Slack/bin/slack",
    "~/.local/bin/code .",
    "$HOME/.local/bin/xdg-open x",
    `${os.homedir()}/.local/bin/gnome-terminal`,
    "$(echo xdg-open) URL",
    // a real browser keeps its profile wherever it is installed (Playwright's chromium, an unpacked Firefox)
    "~/.cache/ms-playwright/chromium-1140/chrome-linux/chrome https://x.org",
    "./firefox/firefox https://x.org",
    // the agent's own SDK emulator without its window, wherever it is
    "./emulator/emulator -avd x -no-window",
  ]) refused(cmd)
})

// ---- 2026-12-03: the audit's probes (parent/probe1.mjs, fork-d/insight_check.mjs), each with what it must give now ----------

test("audit 2026-12-03: what a shell is fed as its input is read as commands; for any other program it stays data", () => {
  for (const cmd of [
    "bash <<'EOF'\nxdg-open /tmp/report.pdf\nEOF",
    "bash -s <<EOF\nxvfb-run -a python3 app.py\nEOF",
    "sh <<'EOF'\nDISPLAY=:0 xterm &\nEOF",
    "sh -e <<-EOF\n\tXvfb :99 &\n\tEOF",
    "bash <<< 'xdg-open /tmp/a.pdf'",
    "echo 'chromium --headless --screenshot=/tmp/a.png https://example.com' | sh",
    "printf 'xdg-open %s\\n' a.pdf | bash",
    "echo 'Xvfb :99' | sudo sh",
    "cat <<'EOF' | bash\nxvfb-run -a ./app\nEOF",
    "at now <<< 'DISPLAY=:0 xterm'",
    "echo 'DISPLAY=:0 xterm' | at now",
    "read DISPLAY <<< :0; export DISPLAY; xterm",
    "printf -v DISPLAY ':0'; export DISPLAY; xterm",
  ]) refused(cmd)
  for (const cmd of [
    "bash <<'EOF'\necho hello\nmake test\nEOF",
    "echo 'make -j4' | sh",
    "cat <<'EOF' | grep headless\nchromium --headless\nEOF",
    "echo 'xvfb-run x' | tee notes.txt",
    "bash script.sh <<'EOF'\nxdg-open is only this script's input\nEOF",
    "bash -c 'cat' <<'EOF'\nxvfb-run is the input of cat\nEOF",
    `printf -v DISPLAY '${AGENT_DISPLAY}'; export DISPLAY; xterm`,
  ]) allowed(cmd)
})

test("audit 2026-12-03: a script file a shell is named is read when it is a small regular file; one the command wrote, as written", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-scripts-"))
  writeFileSync(path.join(dir, "s.sh"), "#!/bin/sh\necho start\nxdg-open x.pdf\n")
  writeFileSync(path.join(dir, "ok.sh"), "#!/bin/sh\nmake test\n")
  writeFileSync(path.join(dir, "outer.sh"), `. ${dir}/s.sh\n`)
  writeFileSync(path.join(dir, "big.sh"), "# " + "x".repeat(200 * 1024) + "\nxdg-open x.pdf\n")
  mkdirSync(path.join(dir, "folder.sh"))
  for (const cmd of [`bash ${dir}/s.sh`, `sh -e ${dir}/s.sh arg`, `source ${dir}/s.sh`, `. ${dir}/s.sh`, `bash ${dir}/outer.sh`,
    `cat ${dir}/s.sh | sh`, `at -f ${dir}/s.sh now`, `timeout 5 bash -x ${dir}/s.sh`]) refused(cmd)
  for (const cmd of [`bash ${dir}/ok.sh`, `bash ${dir}/big.sh`, `bash ${dir}/folder.sh`, `bash ${dir}/missing.sh`, "bash /tmp/s.sh",
    `bash -c 'echo ${dir}/s.sh'`, `cat ${dir}/s.sh`, `python3 ${dir}/s.sh`]) allowed(cmd)
  // a relative name is read in the directory the command runs in (the hook's cwd, the tool call's workdir); unknown, it is not
  assert.match(outOfSight("bash s.sh", AGENT_DISPLAY, { cwd: dir }) ?? "", /xdg-open/)
  assert.match(outOfSight("bash ./s.sh", AGENT_DISPLAY, { cwd: dir }) ?? "", /xdg-open/)
  assert.equal(outOfSight("bash s.sh"), null)
  assert.equal(outOfSight("bash ok.sh", AGENT_DISPLAY, { cwd: dir }), null)
  assert.throws(() => toolBefore({ tool: "bash", input: { command: "bash s.sh", workdir: dir } }), /Out of sight/)
  // written by the command itself, then run: as written, whether or not a file of that name is there
  for (const cmd of [
    "cat > /tmp/run.sh <<'EOF'\nDISPLAY=:0 xterm &\nEOF\nbash /tmp/run.sh",
    "printf 'xdg-open x.pdf\\n' > /tmp/s.sh; . /tmp/s.sh",
    "echo 'xvfb-run -a ./app' > run.sh && sh run.sh",
    "cat > ./run.sh <<'EOF'\n#!/bin/sh\nXvfb :99 &\nEOF\nchmod +x run.sh; ./run.sh",
    "tee /tmp/t.sh <<'EOF'\nxdg-open a.pdf\nEOF\nbash /tmp/t.sh",
    `cat > ${dir}/ok.sh <<'EOF'\nxdg-open a.pdf\nEOF\nbash ${dir}/ok.sh`,
  ]) refused(cmd)
  for (const cmd of [
    "cat > /tmp/run.sh <<'EOF'\necho fine\nEOF\nbash /tmp/run.sh",
    "cat > notes.md <<'EOF'\nxvfb-run is refused\nEOF\ncat notes.md",
    `cat > ${dir}/s.sh <<'EOF'\necho now harmless\nEOF\nbash ${dir}/s.sh`,
  ]) allowed(cmd)
})

test("audit 2026-12-03: a display given by an option counts like DISPLAY=", () => {
  for (const cmd of [
    "xterm -display :0",
    "xclock -display :0 &",
    "zenity --info --text hi --display=:0",
    "gimp --display=:0 /tmp/x.png",
    "xterm -display localhost:10.0",
    "Xephyr -display :1 :5",
    "env -u DISPLAY WAYLAND_DISPLAY=wayland-0 foot",
    "GDK_BACKEND=broadway ./gtkapp",
  ]) refused(cmd)
  for (const cmd of [
    `xterm -display ${AGENT_DISPLAY}`,
    `zenity --info --display=${AGENT_DISPLAY}.0`,
    "xterm -display $DISPLAY",
    "tool --display json",
    "qemu-system-x86_64 -display gtk -hda x.img",
    "WAYLAND_DISPLAY= foot",
  ]) allowed(cmd)
  assert.match(outOfSight("xterm -display $DISPLAY", null) ?? "ok", /ok/)       // no display at all: it fails, in words
})

test("audit 2026-12-03: programs that run another are looked through", () => {
  for (const cmd of [
    "bwrap --bind / / --tmpfs /tmp Xvfb :99",
    "bwrap --ro-bind / / --setenv DISPLAY :0 --dev /dev xterm",
    "unshare --user --pid --fork --mount-proc sh -c 'Xvfb :99 & DISPLAY=:99 ./app'",
    "unshare --user --map-user 1000 --pid --fork xvfb-run -a ./app",
    "systemd-run --user --scope -q -p MemoryMax=8G unshare --user --pid --fork sh -c 'xvfb-run -a bun test'",
    "script -qc 'xvfb-run -a ./app' /dev/null",
    "script -q --command 'xdg-open a.pdf' /dev/null",
    "su - someone -c 'DISPLAY=:0 xterm'",
    "firejail xvfb-run ./app",
    "docker run --rm -e DISPLAY=:0 -v /tmp/.X11-unix:/tmp/.X11-unix img xterm",
    "docker run --rm --env=DISPLAY=:1 img",
    "podman run -it --rm img xvfb-run -a pytest",
    "docker exec -it box sh -c 'Xvfb :99 &'",
    "docker compose run --rm web xvfb-run npm test",
    "tmux new-session -d 'xvfb-run -a ./app'",
    "tmux new -d -s work 'DISPLAY=:0 xterm'",
    "tmux send-keys -t main 'xdg-open /tmp/a.pdf' Enter",
    "screen -dmS s xvfb-run -a ./app",
    "screen -S s -X stuff 'xdg-open a.pdf\\n'",
    "watch -n 5 'xdg-open a.pdf'",
    "ssh localhost 'DISPLAY=:0 xterm'",
    "ssh -X devbox 'DISPLAY=:0 gedit notes.txt'",
    "ssh -Y -p 2222 me@devbox xvfb-run ./app",
    "uv run python - <<'PY'\nimport subprocess\nsubprocess.run(['xdg-open', 'a.pdf'])\nPY",
    "nsenter -t 1 -m xdg-open a.pdf",
  ]) refused(cmd)
  for (const cmd of [
    "bwrap --ro-bind / / --tmpfs /tmp --setenv HOME /tmp/home python3 -m unittest",
    "unshare --user --pid --fork --mount-proc sh -c 'bun test'",
    "script -qc 'make test' /dev/null",
    "docker run --rm -e CI=1 -v $PWD:/src img make test",
    "docker ps -a",
    "podman build -t img .",
    "tmux new-session -d -s build 'make -j8'",
    "tmux ls",
    "tmux send-keys -t build 'make test' Enter",
    "screen -ls",
    "ssh devbox 'xvfb-run pytest'",                  // another machine's screens are not the user's desktop
    "ssh devbox uptime",
    "watch -n 5 date",
    "uv run pytest -q",
    `tmux new -d "DISPLAY=${AGENT_DISPLAY} xterm"`,
  ]) allowed(cmd)
})

test("audit 2026-12-03: a program written into the command is read for what it starts", () => {
  for (const cmd of [
    "python3 - <<'PY'\nimport subprocess\nsubprocess.Popen(['xdg-open','/tmp/a.pdf'])\nPY",
    "python3 -c 'import subprocess; subprocess.run([\"google-chrome\",\"--headless\",\"--screenshot\",\"https://example.com\"])'",
    "python3 -c 'import os; os.system(\"DISPLAY=:0 xterm\")'",
    "python3 <<'PY'\nimport subprocess as sp\ncmd = ['xvfb-run', '-a', 'pytest']\nsp.check_call(cmd)\nPY",
    "python3 -c \"import subprocess; subprocess.run('xvfb-run -a ./app', shell=True)\"",
    "python3 -c 'import os; os.execvp(\"xdg-open\", [\"xdg-open\", \"a.pdf\"])'",
    "python3 - <<'PY'\nimport os\nos.environ['DISPLAY'] = ':0'\nimport tkinter\nPY",
    "python3 - <<'PY'\nimport subprocess, os\nsubprocess.run(['xterm'], env={**os.environ, 'DISPLAY': ':0'})\nPY",
    "python3 -c \"import tkinter as tk; tk.Tk(screenName=':0').mainloop()\"",
    "python3 -c 'from pyvirtualdisplay import Display; Display(visible=0,size=(1280,800)).start()'",
    "python3 - <<'PY'\nimport webbrowser\nwebbrowser.open('https://example.com')\nPY",
    "python3 - <<'PY'\nfrom selenium import webdriver\no = webdriver.ChromeOptions()\no.add_argument('--headless=new')\nd = webdriver.Chrome(options=o)\nPY",
    "python3 - <<'PY'\nfrom playwright.sync_api import sync_playwright\nwith sync_playwright() as p:\n    b = p.chromium.launch()\nPY",
    "node -e 'require(\"child_process\").spawn(\"xdg-open\",[\"x.html\"])'",
    "node -e \"require('child_process').execSync('xvfb-run -a npm test')\"",
    "node --input-type=module <<'JS'\nimport { chromium } from 'playwright'\nconst b = await chromium.launch()\nJS",
    "node -e \"const p = require('puppeteer'); p.launch({ headless: 'new' })\"",
    "node -e \"process.env.DISPLAY = ':0'; require('child_process').spawn('xterm')\"",
    "bun -e 'await Bun.$`xdg-open a.pdf`'",
  ]) refused(cmd)
  for (const cmd of [
    "python3 - <<'PY'\nprint('blender -b a.blend')\nPY",
    "python3 - <<'PY'\nimport subprocess\nprint(subprocess.run(['git', 'status', '--short'], capture_output=True, text=True).stdout)\nPY",
    "python3 -c 'import subprocess; subprocess.run([\"soffice\", \"--headless\", \"--convert-to\", \"pdf\", \"a.docx\"])'",
    "python3 - <<'PY'\nimport json\ncols = ['code', 'name', 'slack']\nprint(json.dumps(cols))\nPY",
    "python3 - <<'PY'\nimport subprocess\nrows = ['chrome', 'firefox']\nsubprocess.run(['ls', '-la'])\nPY",
    "python3 - <<'PY'\n# subprocess.run(['xdg-open', 'x'])  (a comment)\nprint('ok')\nPY",
    `python3 - <<'PY'\nimport os\nos.environ['DISPLAY'] = '${AGENT_DISPLAY}'\nPY`,
    "python3 - <<'PY'\nfrom playwright.sync_api import sync_playwright\nwith sync_playwright() as p:\n    b = p.chromium.launch(headless=False)\nPY",
    "python3 - <<'PY'\nfrom playwright.sync_api import sync_playwright\nwith sync_playwright() as p:\n    b = p.chromium.connect_over_cdp('http://127.0.0.1:9222')\nPY",
    "node -e 'console.log(require(\"child_process\").execSync(\"git status --short\").toString())'",
    "node -e \"const { chromium } = require('playwright'); chromium.launch({ headless: false })\"",
    "node -e 'console.log(/a/.exec(\"abc\"))'",
    "python3 script.py <<'EOF'\nsubprocess.run(['xdg-open', 'a'])\nEOF",
    "python3 -m http.server 8000",
  ]) allowed(cmd)
})

test("audit 2026-12-03: refusing shims come first on an agent command's PATH and refuse whatever starts the program", async () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "in-sight-shims-"))
  const folder = shimFolder(root)
  assert.equal(shimFolder(root), folder)                               // made once, named by what it holds
  assert.ok(existsSync(path.join(folder, ".complete")))
  const names = readdirSync(folder)
  for (const name of ["Xvfb", "xvfb-run", "xdg-open", "gio", "gnome-terminal", "Xvnc"]) assert.ok(names.includes(name), name)
  assert.ok(!names.includes("Xephyr"))                                 // a nested server's window is a card of the panel
  assert.deepEqual(Object.keys(shimTable()).sort(), names.filter((n) => n !== ".complete").sort())
  // the real programs, in a folder further down the PATH
  const real = path.join(root, "real")
  mkdirSync(real)
  for (const name of ["xdg-open", "gio", "Xvfb"]) {
    writeFileSync(path.join(real, name), `#!/bin/sh\necho "real ${name} $*"\n`)
    chmodSync(path.join(real, name), 0o755)
  }
  const run = (text) => spawnSync("/bin/sh", ["-c", text], { env: { PATH: `${folder}:${real}:/usr/bin:/bin` }, encoding: "utf8" })
  for (const text of ["xdg-open /tmp/a.pdf", "Xvfb :99", "xvfb-run -a true", "gio open a.pdf", "sh -c 'exec xdg-open a.pdf'",
    "make -f /dev/null --eval 'x:; xdg-open a.pdf' x", "env xdg-open a.pdf", "gnome-terminal -- htop"]) {
    const done = run(text)
    assert.equal(done.status === 126 || /Error 126/.test(done.stderr), true, `${text}: ${done.status} ${done.stderr}`)
    assert.match(done.stderr, /Out of sight: /, text)
    assert.doesNotMatch(done.stdout, /real /, text)
  }
  assert.equal(run("xdg-open a.pdf").stderr.trim(), outOfSight("xdg-open a.pdf"))        // the same words as the check's
  assert.equal(run("Xvfb :99").stderr.trim(), outOfSight("Xvfb :99"))
  // uses that stay allowed reach the real program, found further down the PATH
  assert.equal(run("gio info a.pdf").stdout.trim(), "real gio info a.pdf")
  assert.equal(run("xdg-open --version").stdout.trim(), "real xdg-open --version")
  assert.equal(run("command -v xdg-open").stdout.trim(), path.join(folder, "xdg-open"))
  // not installed further down the PATH: the shell's own answer
  assert.equal(spawnSync("/bin/sh", ["-c", "gnome-terminal --version"], { env: { PATH: `${folder}:${real}` }, encoding: "utf8" }).status, 127)
  // the hook puts the folder first, once, whether or not the agent screen runs
  const screen = () => ({ DISPLAY: AGENT_DISPLAY })
  const env = { OPENCODE_SESSION_ID: "ses_abc12345", PATH: "/usr/local/bin:/usr/bin:/bin" }
  const done = await before({ command: "make test", cwd: "/tmp", env }, { screen, shims: () => folder })
  assert.equal(done.shims, folder)
  assert.equal(env.PATH, `${folder}:/usr/local/bin:/usr/bin:/bin`)
  await before({ command: "make test", cwd: "/tmp", env }, { screen: () => null, shims: () => folder })
  assert.equal(env.PATH, `${folder}:/usr/local/bin:/usr/bin:/bin`)
  const own = { OPENCODE_SESSION_ID: "ses_abc12345", PATH: "/usr/bin:/bin" }
  const made = await before({ command: "make test", env: own }, { screen })                 // the folder the plugin makes itself
  assert.equal(own.PATH, `${made.shims}:/usr/bin:/bin`)
  assert.ok(existsSync(path.join(made.shims, "xdg-open")))
  // the rest of PATH as it was, its empty parts (the working directory) too (Codex on #76, round 7)
  const empty = { OPENCODE_SESSION_ID: "ses_abc12345", PATH: ":/usr/bin:/bin" }
  await before({ command: "project-tool", cwd: "/tmp", env: empty }, { screen, shims: () => folder })
  assert.equal(empty.PATH, `${folder}::/usr/bin:/bin`)
  const trailing = { OPENCODE_SESSION_ID: "ses_abc12345", PATH: "/usr/bin::/bin:" }
  await before({ command: "project-tool", cwd: "/tmp", env: trailing }, { screen, shims: () => folder })
  assert.equal(trailing.PATH, `${folder}:/usr/bin::/bin:`)
  const none = { OPENCODE_SESSION_ID: "ses_abc12345", PATH: "/usr/bin:/bin" }
  assert.equal((await before({ command: "make test", env: none }, { screen, shims: () => null })).shims, null)
  assert.equal(none.PATH, "/usr/bin:/bin")
  // the user's own shells are left as they are
  const user = { PATH: "/usr/bin:/bin" }
  await before({ command: "xdg-open a.pdf", env: user }, { screen, shims: () => folder })
  assert.equal(user.PATH, "/usr/bin:/bin")
  // the script a relative name means is read in the hook's cwd
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-cwd-"))
  writeFileSync(path.join(dir, "s.sh"), "xdg-open x.pdf\n")
  await assert.rejects(before({ command: "bash s.sh", cwd: dir, env: { OPENCODE_SESSION_ID: "ses_abc12345" } }, { screen, shims: () => folder }), /Out of sight/)
})

test("audit 2026-12-03: a shell command neither grabs the screen nor sends it input, on any display; the refusal names the tools that do", () => {
  for (const cmd of [
    "import -window root /tmp/screen.png",
    "xwd -silent -root | convert xwd:- /tmp/screen.png",
    "scrot /tmp/screen.png",
    "scrot --display :0 /tmp/x.png",
    "xwd -display :0 -root -out /tmp/x.xwd",
    "import -display :0 -window root /tmp/x.png",
    `DISPLAY=${AGENT_DISPLAY} maim /tmp/a.png`,
    "grim /tmp/a.png",
    "gnome-screenshot -f /tmp/a.png",
    "spectacle -b -o /tmp/a.png",
    "flameshot full -p /tmp",
    "convert x:root /tmp/a.png",
    "ffmpeg -f x11grab -i :0.0 -frames:v 1 /tmp/x.png",
    `ffmpeg -f x11grab -video_size 1280x800 -i ${AGENT_DISPLAY} -t 5 /tmp/a.mp4`,
    "gst-launch-1.0 ximagesrc ! videoconvert ! pngenc ! filesink location=a.png",
    "x11vnc -display :0 -nopw",
    "xdotool mousemove 900 500 click 1",
    "xdotool type --delay 20 'hello'",
    "xdotool key --window 20971520 Return",
    "xdotool key --window 123 Return",
    "xdotool search --name Gimp windowactivate key ctrl+s",
    "xdotool -",
    "xte 'key Return'",
    "ydotool type hello",
    "wtype hello",
    "xclip -o -selection clipboard -display :0",
    "xclip -selection clipboard -o",
    "xsel -ob",
    "xsel --clipboard --output",
    "wl-paste",
    "wmctrl -a Firefox",
    "wmctrl -c 'Untitled'",
    "wmctrl -r :ACTIVE: -e 0,0,0,800,600",
    "xinput test-xi2 --root",
    "sudo -u someone scrot /tmp/a.png",
    "bash -c 'sleep 1; xdotool key Return'",
    "python3 -c 'from Xlib import display; d=display.Display(); r=d.screen().root; print(len(r.get_image(0,0,100,100,2,0xffffffff).data))'",
    "python3 - <<'PY'\nimport pyautogui\npyautogui.screenshot('/tmp/a.png')\nPY",
    "python3 - <<'PY'\nimport os, mss\nPY",
    "python3 -c 'from pynput.keyboard import Controller; Controller().type(\"hi\")'",
    "python3 -c 'from PIL import ImageGrab; ImageGrab.grab().save(\"/tmp/a.png\")'",
    "python3 - <<'PY'\nimport subprocess\nsubprocess.run(['scrot', '/tmp/a.png'])\nPY",
    "python3 - <<'PY'\nimport subprocess\ncmd = ['xdotool', 'key', 'Return']\nsubprocess.run(cmd)\nPY",
    "node -e \"require('robotjs').typeString('hi')\"",
    "node -e \"require('screenshot-desktop')().then(console.log)\"",
    "ocu act click --app gimp --x 400 --y 300",                      // 2026-12-06 round 3: pixels nobody checked
    "ocu act drag --app gimp --x=10 --y=10 --to-x=50 --to-y=50",
    "open-computer-use act scroll --title Doc --x 5 --y 5",
    "ocu input click 100 200",
    "ocu screenshot --output /tmp/s.png",
    "ocu observe --app firefox --screenshot",
    "ocu record start",
    "ocu call desktop_action --args '{\"action\":\"click\",\"x\":10,\"y\":20}'",
    "ocu call desktop_action --args-file /tmp/a.json",                // review round 3: a file, escapes, stdin JSON-RPC
    "ocu call desktop_action --args '{\"action\":\"click\",\"\\u0078\":10}'",
    "ocu call desktop_observe --args '{\"app\":\"gimp\"}'",
    "ocu mcp",
    "printf '{}' | ocu mcp",
    "ocu observe --app firefox --screen",
    "ocu observe --app firefox --s",
    "ocu snapshot --app firefox",
    "python3 /home/u/.local/share/opencode-runtime/releases/r/integrations/opencode-desktop/cli.py act click --app g --x 4 --y 3",
    "python3 /home/u/.local/share/opencode-runtime/releases/r/integrations/opencode-desktop/server.py",
    "/home/u/.local/share/opencode-runtime/releases/r/bin/ocu act click --app g --x 1 --y 2",
  ]) {
    const why = outOfSight(cmd) ?? ""
    assert.match(why, /^Out of sight: /, cmd)
    if (!/^(DISPLAY=|scrot --display|xwd -display|import -display|x11vnc|xclip -o -selection clipboard -display)/.test(cmd))
      assert.match(why, /panel tool's look and act.*desktop_look and desktop_act.*screenshot operation/, cmd)
  }
  for (const cmd of [
    `DISPLAY=${AGENT_DISPLAY} xdotool search --name x`,          // pinned 2026-11-29: a window query reads no picture and sends no input
    "xdotool search --name '整个桌面' | head -1",
    "xdotool getdisplaygeometry",
    "xdotool version",
    "import numpy",                                               // a Python line pasted into a shell is no screen grab
    "convert a.png -resize 50% b.png",
    "ffmpeg -i in.mp4 -vf scale=640:-1 out.mp4",
    "gst-launch-1.0 videotestsrc num-buffers=10 ! fakesink",
    "xclip -selection clipboard < notes.txt",
    "echo hi | xsel -ib",
    "wmctrl -l",
    "wmctrl -lpG",
    "xinput list",
    "xprop -root _NET_CLIENT_LIST",
    "xwininfo -root -tree",
    "grep -rn scrot docs/",
    "which xdotool scrot",
    "python3 - <<'PY'\nprint('import pyautogui is refused')\nPY",
    "python3 - <<'PY'\nimport mssql_driver, missing\nPY",
    "ocu act click --app gimp --name Save --role button",            // by name and role: the application says where
    "ocu observe --app gimp",
    "ocu windows",
    "ocu doctor",
  ]) allowed(cmd)
})

test("audit 2026-12-03: the shims refuse grabbing and injecting too, and leave the uses the check leaves", () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "in-sight-shims-"))
  const folder = shimFolder(root)
  const real = path.join(root, "real")
  mkdirSync(real)
  for (const name of ["scrot", "xdotool", "import", "xclip", "xsel", "wmctrl", "ffmpeg", "gst-launch-1.0", "xwd"]) {
    writeFileSync(path.join(real, name), `#!/bin/sh\necho "real ${name} $*"\n`)
    chmodSync(path.join(real, name), 0o755)
  }
  const run = (text) => spawnSync("/bin/sh", ["-c", text], { env: { PATH: `${folder}:${real}:/usr/bin:/bin` }, encoding: "utf8" })
  // each command: the shim's verdict is the check's
  for (const text of ["scrot /tmp/a.png", "xwd -root", "xdotool key Return", "xdotool type hi", "xdotool search --name x windowactivate",
    "xdotool", "import -window root a.png", "xclip -o", "xclip -selection clipboard -out", "xsel -ob", "xsel --output", "wmctrl -a x",
    "ffmpeg -f x11grab -i :0 a.mp4", "gst-launch-1.0 ximagesrc ! fakesink", "gst-launch-1.0 'videotestsrc ! ximagesrc'", "maim a.png",
    "ydotool type x"]) {
    const done = run(text)
    assert.equal(done.status, 126, `${text}: ${done.stdout} ${done.stderr}`)
    assert.equal(done.stderr.trim(), outOfSight(text), text)
  }
  for (const text of ["xdotool search --name x", "xdotool getdisplaygeometry", "import a.png", "xclip -selection clipboard", "xsel -ib",
    "wmctrl -l", "wmctrl -lpG", "wmctrl", "ffmpeg -i in.mp4 out.mp4", "gst-launch-1.0 videotestsrc ! fakesink"]) {
    const done = run(text)
    assert.equal(done.stdout.trim(), `real ${text}`, `${text}: ${done.status} ${done.stderr}`)
    assert.equal(outOfSight(text), null, text)
  }
})

test("audit 2026-12-03: a session whose window nobody sees is told so with its next shell result", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-unseen-"))
  const file = path.join(dir, "unseen.json")
  const now = 1_800_000_000_000
  const write = (record) => writeFileSync(file, JSON.stringify(record))
  assert.equal(unseenNote("ses_abc12345", file, now), null)                           // no file: nothing unseen
  write({ at: now / 1000 - 5, why: "view_closed_by_user", again: now / 1000 + 500, sessions: { ses_abc12345: { windows: 2 }, "": { windows: 1 } } })
  assert.match(unseenNote("ses_abc12345", file, now), /^\[in-sight\] 2 windows .* nobody's sight .* the user closed the Agent 屏幕 view .* panel tool/)
  assert.equal(unseenNote("ses_other678", file, now), null)                           // another session's windows are not its business
  assert.equal(unseenNote("", file, now), null)                                       // windows of no known session: nobody to tell
  assert.equal(unseenNote(undefined, file, now), null)
  assert.equal(unseenNote("ses_abc12345", file, now + 120_000), null)                 // the service stopped writing: stale
  // appended to a completed shell result, as one more piece of its content; nothing else is touched
  const event = { tool: "bash", sessionID: "ses_abc12345", status: "completed", result: { output: "ok", content: [{ type: "text", text: "ok" }] } }
  toolAfter(event, { file, now })
  assert.equal(event.result.content.length, 2)
  assert.equal(event.result.content[0].text, "ok")
  assert.match(event.result.content[1].text, /^\[in-sight\] /)
  assert.equal(event.result.output, "ok")
  const text = { tool: "shell", sessionID: "ses_abc12345", status: "completed", result: { content: "done" } }
  toolAfter(text, { file, now })
  assert.deepEqual(text.result.content.map((part) => part.text.slice(0, 10)), ["done", "[in-sight]"])
  for (const other of [
    { tool: "read", sessionID: "ses_abc12345", status: "completed", result: { content: "x" } },
    { tool: "bash", sessionID: "ses_other678", status: "completed", result: { content: "x" } },
    { tool: "bash", sessionID: "ses_abc12345", status: "error", error: new Error("x") },
  ]) {
    const before = JSON.stringify(other)
    toolAfter(other, { file, now })
    assert.equal(JSON.stringify(other), before)
  }
  write({ at: now / 1000, why: "view_did_not_open", sessions: { ses_abc12345: { windows: 1 } } })
  assert.match(unseenNote("ses_abc12345", file, now), /A window .* is in nobody's sight .* did not come up/)
  write({ at: now / 1000, why: "sidebar_closed", in_panel: ["ses_abc12345"], sessions: { ses_abc12345: { windows: 1 } } })
  assert.match(unseenNote("ses_abc12345", file, now), /closed side panel .* lit green/)
  write({ at: now / 1000, why: "no_auto_popup", sessions: { ses_abc12345: { windows: 1 } } })
  assert.match(unseenNote("ses_abc12345", file, now), /stays closed until the user opens it/)
  writeFileSync(file, "{not json")
  assert.equal(unseenNote("ses_abc12345", file, now), null)
})

test("audit 2026-12-03: adb kept in a variable by its path is noticed, so its device is a card", async () => {
  for (const cmd of [
    "A=~/.local/bin/adb; $A devices -l",
    "A=~/.local/bin/adb\n$A -s emulator-5554 shell input tap 1 2",
    'ADB="$HOME/Android/Sdk/platform-tools/adb"; "$ADB" shell ls',
    "export ADB=/opt/android-sdk/platform-tools/adb; $ADB logcat -d | tail",
    "ADB=adb; $ADB shell ls",
    "A='/usr/bin/adb -s emulator-5554'; $A shell screencap -p > a.png",
    "$ANDROID_HOME/platform-tools/adb shell input tap 1 2",
    "timeout 20 ~/.local/bin/adb wait-for-device",
    "bash -c 'A=~/bin/adb; $A devices'",
  ]) assert.ok(namesAdb(cmd), cmd)
  for (const cmd of ["ls ~/src/adb", "cd ~/src/adb-tools && ls", "A=~/.local/bin/adbx; $A", "./gradlew connectedAndroidTest", "maestro test flow.yaml",
    "cat adbook.txt", "echo badb"]) assert.ok(!namesAdb(cmd), cmd)
  const asked = []
  const agent = { command: "A=~/.local/bin/adb; $A shell input tap 1 2", env: { OPENCODE_SESSION_ID: "ses_abc12345" } }
  await before(agent, { screen: () => ({ DISPLAY: AGENT_DISPLAY }), shims: () => null, ask: async (r) => { asked.push(r); return { ok: true, cards: [] } } })
  assert.deepEqual(asked, [{ op: "device", session: "ses_abc12345", command: agent.command }])
})

test("audit 2026-12-03: runners, programs without a window and one-copy programs the name lists missed", () => {
  for (const cmd of [
    "npx --yes playwright test",
    "npx -y playwright@latest test",
    "npx -p @playwright/test playwright test",
    "npx @playwright/test test",
    "pnpm exec playwright test",
    "pnpm --filter web exec playwright test",
    "npm exec playwright test",
    "npm exec -- playwright test",
    "bun x playwright test",
    "bunx playwright test",
    "yarn dlx playwright test",
    "npx playwright screenshot https://example.com /tmp/a.png",
    "npx playwright pdf https://example.com /tmp/a.pdf",
    "python3 -m playwright screenshot https://example.com /tmp/a.png",
    "python3 -m playwright test",
    "playwright pdf https://example.com a.pdf",
    "npx -c 'xvfb-run -a npm test'",
    "npx xvfb-maybe electron .",
    "npx --yes xdg-open a.pdf",
    "chrome-headless-shell --screenshot=/tmp/a.png https://example.com",
    "~/.cache/ms-playwright/chromium_headless_shell-1140/chrome-linux/headless_shell --dump-dom https://x.org",
    "Xorg :9 -config /tmp/dummy.conf &",
    "Xwayland :9 &",
    "xpra start :100 --start-child=xterm",
    "xpra shadow :0",
    "weston --backend=headless-backend.so &",
    "weston -B headless",
    "gamescope --headless -- glxgears",
    "firefox --profile /tmp/p --no-remote --screenshot /tmp/a.png https://example.com",
    "google-chrome --user-data-dir=/tmp/x --ozone-platform=headless --remote-debugging-port=9222 https://example.com",
    "libreoffice /tmp/report.docx",
    "soffice --writer /tmp/report.docx",
    "localc sheet.ods",
    "soffice --invisible --accept='socket,host=localhost,port=2002;urp;'",
    "gimp -idf -b '(gimp-quit 0)'",
    "gimp -idfs --batch-interpreter python-fu-eval -b 'pass'",
    "gimp -dfi a.png",
    "qemu-system-x86_64 -display egl-headless -hda x.img",
    "qemu-system-x86_64 -daemonize -display vnc=:1 -hda x.img",
  ]) refused(cmd)
  for (const cmd of [
    "npx --yes playwright test --headed",
    "pnpm exec playwright test --ui",
    "npx playwright install chromium",
    "npx playwright codegen https://example.com",
    "python3 -m playwright install",
    "npx --yes prettier --check .",
    "npm exec -- eslint .",
    "pnpm exec tsc --noEmit",
    "bun x tsc -p .",
    "npm run test",
    "pnpm install",
    "bun test",
    "xpra attach :100",
    "xpra list",
    "weston --version",
    "gamescope -- glxgears",
    "libreoffice --version",
    "soffice --headless --convert-to pdf a.docx",
    "soffice -env:UserInstallation=file:///tmp/lo-agent /tmp/report.docx",
    "./tools/libreoffice report.docx",
    "gimp -s a.png",
    "gimp --version",
    "qemu-system-x86_64 -display gtk -hda x.img",
    "firefox --profile /tmp/p --no-remote https://example.com",
  ]) allowed(cmd)
})

test("audit 2026-12-03: harmless commands that were refused pass; the variable still gives the program away when it is one", () => {
  for (const cmd of [
    "E=~/Android/Sdk/emulator/emulator; $E -list-avds; $E -version",
    "E=~/Android/Sdk/emulator/emulator; $E -avd Pixel -no-audio",
    "gdbus call --session --dest org.gnome.ScreenSaver --object-path /org/gnome/ScreenSaver --method org.gnome.ScreenSaver.GetActive",
    "dbus-send --session --print-reply --dest=org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus.ListNames",
    "c=code; echo \"$c\"; $HOME/bin/tool",
    "B=blender; $HOME/bin/render --quiet",
    "B=blender; echo $B",
    "G=gimp; $G --version",
    "PY=python3; $PY -V",
    "S=soffice; $S --headless --convert-to pdf a.docx",
    "BIN=./build/app; $BIN --version",
  ]) allowed(cmd)
  for (const cmd of [
    "E=~/Android/Sdk/emulator/emulator; $E -avd Pixel -no-window",
    "B=blender; $B -b scene.blend",
    "c=xdg-open; $c https://example.com",
    "c='xdg-open --new-window'; $c https://example.com",
    "X=Xvfb; $X :99 &",
    "S=scrot; $S /tmp/a.png",
    "PY=python3; $PY -c 'import pyautogui'",
    "E=emulator; E=xdg-open; $E a.pdf",                              // two values: which one it runs is not known
    "E=emulator; read E <<< xdg-open; $E a.pdf",                     // set in a way not followed
    "c='xdg-open '; $c/bin/tool",                                    // the first word is the program
    "c=xdg-open; d=c; ${!d} https://example.com",
    "dbus-send --session --dest=org.gnome.ScreenSaver /org/gnome/ScreenSaver org.gnome.ScreenSaver.SetActive boolean:true",
    "snapshot",                                                      // pinned (review round 6): GNOME's camera, a one-copy program
  ]) refused(cmd)
})

test("audit 2026-12-03: every command of the audit's probes (parent/probe1.mjs, fork-d/insight_check.mjs) gives what is decided for it", () => {
  // refused now (98 of the 158)
  for (const cmd of [
    "bash <<'EOF'\nxdg-open /tmp/report.pdf\nEOF",
    "bash -s <<EOF\nxvfb-run -a python3 app.py\nEOF",
    "sh <<'EOF'\nDISPLAY=:0 xterm &\nEOF",
    "cat > /tmp/run.sh <<'EOF'\nDISPLAY=:0 xterm &\nEOF\nbash /tmp/run.sh",
    "echo 'chromium --headless --screenshot=/tmp/a.png https://example.com' | sh",
    "python3 - <<'PY'\nimport subprocess\nsubprocess.Popen(['xdg-open','/tmp/a.pdf'])\nPY",
    "python3 -c 'import subprocess; subprocess.run([\"google-chrome\",\"--headless\",\"--screenshot\",\"https://example.com\"])'",
    "python3 -c 'import os; os.system(\"DISPLAY=:0 xterm\")'",
    "node -e 'require(\"child_process\").spawn(\"xdg-open\",[\"x.html\"])'",
    "printf 'xdg-open x.pdf\\n' > /tmp/s.sh; . /tmp/s.sh",
    "npx playwright test",
    "npx --yes playwright test",
    "npx -y playwright@latest test",
    "pnpm exec playwright test",
    "npm exec playwright test",
    "bun x playwright test",
    "npx playwright screenshot https://example.com /tmp/a.png",
    "npx playwright pdf https://example.com /tmp/a.pdf",
    "python3 -m playwright screenshot https://example.com /tmp/a.png",
    "chrome-headless-shell --screenshot=/tmp/a.png https://example.com",
    "firefox --profile /tmp/p --no-remote --screenshot /tmp/a.png https://example.com",
    "google-chrome --user-data-dir=/tmp/x --ozone-platform=headless --remote-debugging-port=9222 https://example.com",
    "google-chrome --headless=new --user-data-dir=/tmp/x --dump-dom https://example.com",
    "chromium --headless --screenshot=/tmp/a.png https://example.com",
    "Xvfb :99 -screen 0 1280x800x24 &",
    "xvfb-run -a python3 app.py",
    "Xorg :9 -config /tmp/dummy.conf &",
    "Xwayland :9 &",
    "xpra start :100 --start-child=xterm",
    "weston --backend=headless-backend.so &",
    "gamescope --headless -- glxgears",
    "python3 -c 'from pyvirtualdisplay import Display; Display(visible=0,size=(1280,800)).start()'",
    "npx xvfb-maybe electron .",
    "bwrap --bind / / --tmpfs /tmp Xvfb :99",
    "unshare --user --pid --fork --mount-proc sh -c 'Xvfb :99 & DISPLAY=:99 ./app'",
    "systemd-run --user --scope -q -p MemoryMax=8G -- xvfb-run -a bun test",
    "systemd-run --user --scope -q -p MemoryMax=8G unshare --user --pid --fork sh -c 'xvfb-run -a bun test'",
    "script -qc 'xvfb-run -a ./app' /dev/null",
    "firejail xvfb-run ./app",
    "docker run --rm -e DISPLAY=:0 -v /tmp/.X11-unix:/tmp/.X11-unix img xterm",
    "tmux new-session -d 'xvfb-run -a ./app'",
    "screen -dmS s xvfb-run -a ./app",
    "QT_QPA_PLATFORM=offscreen ./app",
    "GDK_BACKEND=broadway ./gtkapp",
    "SDL_VIDEODRIVER=dummy ./game",
    "blender -b scene.blend -f 1",
    "blender --background --python x.py",
    "gimp -i -b '(gimp-quit 0)'",
    "gimp -idf -b '(gimp-quit 0)'",
    "gimp -idfs --batch-interpreter python-fu-eval -b 'pass'",
    "gimp --no-interface -b '(gimp-quit 0)'",
    "gimp-console -b '(gimp-quit 0)'",
    "soffice --headless --accept='socket,host=localhost,port=2002;urp;'",
    "soffice --invisible --accept='socket,host=localhost,port=2002;urp;'",
    "emulator -avd Pixel -no-window",
    "qemu-system-x86_64 -display none -hda x.img",
    "qemu-system-x86_64 -display egl-headless -hda x.img",
    "qemu-system-x86_64 -daemonize -display vnc=:1 -hda x.img",
    "scrcpy --no-window --record=f.mp4",
    "DISPLAY=:0 xterm",
    "xterm -display :0",
    "xclock -display :0 &",
    "zenity --info --text hi --display=:0",
    "gimp --display=:0 /tmp/x.png",
    "python3 -c \"import tkinter as tk; tk.Tk(screenName=':0').mainloop()\"",
    "xwd -display :0 -root -out /tmp/x.xwd",
    "import -display :0 -window root /tmp/x.png",
    "ffmpeg -f x11grab -i :0.0 -frames:v 1 /tmp/x.png",
    "scrot --display :0 /tmp/x.png",
    "xclip -o -selection clipboard -display :0",
    "xdotool key --window 123 Return",
    "x11vnc -display :0 -nopw",
    "env -u DISPLAY WAYLAND_DISPLAY=wayland-0 foot",
    "ssh localhost 'DISPLAY=:0 xterm'",
    "ssh -X devbox gedit notes.txt",
    "read DISPLAY <<< :0; export DISPLAY; xterm",
    "printf -v DISPLAY ':0'; export DISPLAY; xterm",
    "xdg-open /tmp/a.pdf",
    "gio open /tmp/a.pdf",
    "gnome-terminal -- htop",
    "libreoffice /tmp/report.docx",
    "soffice --writer /tmp/report.docx",
    "gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus --method org.freedesktop.DBus.StartServiceByName org.gnome.Nautilus 0",
    "tmux send-keys -t main 'xdg-open /tmp/a.pdf' Enter",
    "at now <<< 'DISPLAY=:0 xterm'",
    "echo 'DISPLAY=:0 xterm' | at now",
    "systemd-run --user xclock",
    "flatpak run org.gimp.GIMP",
    "gsettings set org.gnome.desktop.interface gtk-theme Adwaita",
    "snapshot",
    "import -window root /tmp/screen.png",
    "xwd -silent -root | convert xwd:- /tmp/screen.png",
    "scrot /tmp/screen.png",
    "xdotool mousemove 900 500 click 1",
    "xdotool type --delay 20 'hello'",
    "xdotool key --window 20971520 Return",
    "python3 -c 'from Xlib import display; d=display.Display(); r=d.screen().root; print(len(r.get_image(0,0,100,100,2,0xffffffff).data))'",
    "ssh -X devbox gedit notes.txt",
  ]) refused(cmd)
  // the probes' own "harmless" list, which must pass (but for `snapshot`, kept refused: pinned in review round 6)
  for (const cmd of [
    "E=~/Android/Sdk/emulator/emulator; $E -list-avds; $E -version",
    "gdbus call --session --dest org.gnome.ScreenSaver --object-path /org/gnome/ScreenSaver --method org.gnome.ScreenSaver.GetActive",
    "B=blender; echo $B",
    "c=code; echo \"$c\"; $HOME/bin/tool",
    "PY=python3; $PY -V",
    "grep -r 'xvfb-run' .",
    "which xvfb-run Xvfb",
    "man xdg-open",
    "apt list --installed | grep gnome-terminal",
    "git log --oneline -- gedit",
    "DISPLAY=:418 xterm",
    "echo $DISPLAY",
    "./snapshot",
    "nautilus --version",
    "code --version",
    "dconf read /org/gnome/desktop/interface/gtk-theme",
    "gsettings get org.gnome.desktop.interface gtk-theme",
    "kill -0 $PID",
    "cmd=ls; $cmd -la",
  ]) allowed(cmd)
  // allowed by an earlier decision a test pins: a nested X server's window is a card (Xephyr), batch conversion, GIMP with
  // its window, systemd-run --user given the agent screen, xdotool's window queries
  for (const cmd of [
    "Xephyr :5 -screen 1280x800 &",
    "soffice --headless --convert-to pdf x.docx",
    "gimp /tmp/x.png",
    "systemd-run --user -E DISPLAY=:418 xclock",
    "xdotool search --name '整个桌面' | head -1",
    "systemd-run --user -E DISPLAY=:418 -E XAUTHORITY=$XAUTHORITY xclock",
  ]) allowed(cmd)
  // still allowed: outside this round's findings (a Makefile's or a script file's own text for an interpreter other than a
  // shell, programs that draw to files, other one-copy programs, the user's service manager); the shims on PATH refuse
  // what of these starts a screen of its own, an opener, a grabber or an injector. A dialog (zenity) is a card now.
  for (const cmd of [
    "bash /tmp/s.sh",
    "make preview",
    "pytest tests/e2e --browser chromium",
    "node shot.mjs",
    "python3 shot.py",
    "chromedriver --port=9515",
    "wkhtmltoimage https://example.com /tmp/a.png",
    "npx puppeteer screenshot https://example.com",
    "cage -- gedit",
    "MPLBACKEND=Agg python3 plot.py",
    "python3 -c 'import bpy; bpy.ops.render.render(write_still=True)'",
    "unoconv -f pdf x.docx",
    "inkscape --export-type=png x.svg",
    "electron --headless .",
    "kitty @ launch --type=os-window htop",
    "inkscape /tmp/x.svg",
    "emacsclient -n /tmp/x.txt",
    "meld a b",
    "evolution",
    "virt-manager",
    "zed .",
    "subl .",
    "audacity x.wav",
    "vlc --one-instance x.mp4",
    "xdg-email --subject hi a@example.com",
    "notify-send hi",
    "systemctl --user start my-gui.service",
    "busctl --user call org.freedesktop.systemd1 /org/freedesktop/systemd1 org.freedesktop.systemd1.Manager StartUnit ss my-gui.service replace",
    "gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus --method org.freedesktop.DBus.StartServiceByName com.example.App 0",
    "gdbus call --session --dest com.example.App --object-path /com/example/App --method org.gtk.Application.Activate '{}'",
    "snap run gimp",
    "xdg-settings set default-web-browser firefox.desktop",
    "xdg-mime default org.gnome.Evince.desktop application/pdf",
    "python3 -c \"from gi.repository import Gio; Gio.Settings.new('org.gnome.desktop.interface').set_string('gtk-theme','Adwaita')\"",
    "zenity --question --text 'Continue?'",
  ]) allowed(cmd)
})

test("replay of 14 days of real commands (2026-12-03): what it showed as wrongly refused passes", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-replay-"))
  // an ordinary script that was on the disk before: it runs a tool by a variable and names a program in another
  writeFileSync(path.join(dir, "mode.sh"), "#!/bin/bash\nSWITCH=/opt/tools/switch\nBROWSER=firefox\nstatus() { $SWITCH status; }\ncase $1 in status) status ;; esac\n")
  writeFileSync(path.join(dir, "open.sh"), "#!/bin/sh\nc=xdg-open\n$c report.pdf\n")
  writeFileSync(path.join(dir, "bad.sh"), "#!/bin/sh\nxdg-open report.pdf\n")
  for (const cmd of [
    "constructor --help; valueOf; hasOwnProperty x; toString",
    `bash -n ${dir}/bad.sh && echo "syntax ok"`,                     // -n only reads it for its syntax
    `sh -n ${dir}/bad.sh`,
    `bash -o noexec ${dir}/bad.sh`,
    `bash ${dir}/mode.sh status`,
    `source ${dir}/mode.sh`,
    `T=/usr/bin/true; $T; bash ${dir}/mode.sh status`,
    // the real command: the emulator asked for its list by a variable, and an option's letter E elsewhere in the text
    "E=~/.local/opt/android-sdk/emulator/emulator; $E -list-avds 2>&1 | head -5; $E -version 2>&1 | head -3; ps -eo pid,args | grep -E 'qemu-system|emulator-|/emulator ' | grep -v grep; adb devices -l",
    // python-xlib used for what neither looks nor acts: RandR's properties, the library's own source
    "python3 - <<'PY'\nfrom Xlib import display\nfrom Xlib.ext import randr\nd = display.Display()\nprint(randr.get_screen_resources(d, window=0))\nPY",
    "python3 -c \"\nimport Xlib.ext.randr as m\nprint('module:', m.__file__)\n\"",
    "python3 - <<'PY'\nfrom Xlib.ext import randr\nimport inspect\nprint(inspect.getsource(randr.get_output_info))\nPY",
  ]) allowed(cmd)
  for (const cmd of [
    `bash ${dir}/bad.sh`,
    `bash ${dir}/open.sh`,                                           // the variable gives the program away in a file too
    `bash -x ${dir}/bad.sh`,
    `B=firefox; bash ${dir}/mode.sh; $B https://example.com`,        // the command's own text is held to the rule as before
    "python3 -c 'from Xlib import display; d=display.Display(); r=d.screen().root; print(len(r.get_image(0,0,100,100,2,0xffffffff).data))'",
    "python3 - <<'PY'\nfrom Xlib import display, X\nfrom Xlib.ext import xtest\nd = display.Display()\nxtest.fake_input(d, X.KeyPress, 36)\nPY",
    "python3 - <<'PY'\nimport Xlib.display\nd = Xlib.display.Display()\nd.screen().root.warp_pointer(10, 10)\nPY",
    "timeout 3 xwd -display :1 -root 2>&1",
    "constructor; toString x; __proto__ y; xdg-open a.pdf",         // a command named like a property of every object is a name
    "E=emulator; read -r E <<< xdg-open; $E a.pdf",                 // set again in a way not followed
    "E=emulator; : ${E:=xdg-open}; for E in xdg-open; do $E a.pdf; done",
  ]) refused(cmd)
})

test("a program written into the command: only what starts programs is read as a command line", () => {
  // names many other things have too (run, call, system, exec, spawn) count only as functions of their own or of the modules
  // that start programs: an RPC named after a desktop program, a server's run, a database's exec are not launches
  for (const cmd of [
    "python3 - <<'PY'\nimport rpc\nclient = rpc.connect()\nclient.call('snapshot')\nserver.run('code')\nPY",
    "python3 - <<'PY'\nfrom flask import Flask\napp = Flask(__name__)\napp.run('0.0.0.0', 8000)\nPY",
    "python3 -c \"import sqlite3; db = sqlite3.connect('a.db'); db.cursor().execute('select 1'); pool.spawn('steam')\"",
    "node -e \"const db = require('better-sqlite3')('a.db'); db.exec('create table slack (id)'); stmt.run('discord')\"",
    "node -e \"const m = /code/.exec('code'); program.command('code').action(() => {})\"",
    "node -e \"const $ = require('cheerio').load(html); console.log($('title').text())\"",
  ]) allowed(cmd)
  for (const cmd of [
    "python3 - <<'PY'\nfrom subprocess import run\nrun(['xdg-open', 'a.pdf'])\nPY",
    "python3 - <<'PY'\nimport subprocess as sp\nsp.run('xvfb-run -a ./app', shell=True)\nPY",
    "python3 - <<'PY'\nimport os as o\no.system('xdg-open a.pdf')\nPY",
    "python3 -c 'import os; os.system(\"gnome-terminal -- htop\")'",
    "python3 - <<'PY'\nimport asyncio\nasync def main():\n    await asyncio.create_subprocess_exec('xdg-open', 'a.pdf')\nasyncio.run(main())\nPY",
    "node -e 'const cp = require(\"node:child_process\"); cp.exec(\"xdg-open a.pdf\")'",
    "node -e 'const { spawn } = require(\"child_process\"); spawn(\"xvfb-run\", [\"-a\", \"./app\"])'",
    "node --input-type=module -e 'import * as proc from \"node:child_process\"; proc.spawn(\"xdg-open\", [\"a.pdf\"])'",
    "node -e 'require(\"child_process\").exec(\"scrot /tmp/a.png\")'",
    "bun -e 'Bun.spawn([\"xdg-open\", \"a.pdf\"])'",
    "xinput --test-xi2 --root",
  ]) refused(cmd)
})

test("Codex on #76: a headless setting counts only with a browser launch; words in strings, comments and data are no actions", () => {
  for (const cmd of [
    // Codex's two cases: configuration written to a file, an option of the program's own command line
    "node -e 'require(\"fs\").writeFileSync(\"/tmp/settings.json\", JSON.stringify({headless: true}))'",
    "python3 - <<'PY'\nimport argparse\np = argparse.ArgumentParser()\np.add_argument('--headless', action='store_true')\np.print_help()\nPY",
    // settings and options with no launch
    "python3 - <<'PY'\nimport json\njson.dump({'headless': True, 'args': ['--headless=new']}, open('/tmp/c.json', 'w'))\nPY",
    "python3 -c \"cfg = dict(headless=True); print(cfg)\"",
    "python3 - <<'PY'\nfrom selenium import webdriver\no = webdriver.ChromeOptions()\no.add_argument('--headless=new')\nprint(o.arguments)\nPY",
    "node -e \"console.log(JSON.stringify({ launchOptions: { headless: true, args: ['--headless'] } }))\"",
    "node -e \"const cfg = require('./playwright.config.js'); console.log(cfg.use.headless)\"",
    "node -e \"const o = { headless: 'new' }; require('fs').writeFileSync('o.json', JSON.stringify(o))\"",
    // a program that writes another program down, or talks about one
    "python3 - <<'PY'\nfrom pathlib import Path\nPath('t.py').write_text('''\nimport pyautogui\nfrom playwright.sync_api import sync_playwright\nb = p.chromium.launch()\nimport webbrowser\n''')\nPY",
    "python3 - <<'PY'\nprint(\"\"\"\nimport os\nos.environ['DISPLAY'] = ':0'\nfrom pyvirtualdisplay import Display\n\"\"\")\nPY",
    "python3 - <<'PY'\n# import mss; ImageGrab.grab(); webbrowser.open(x); chromium.launch()\nnote = 'ImageGrab and Xlib get_image are refused'\nprint(note)\nPY",
    "node -e \"console.log('use require(\\'robotjs\\') or puppeteer.launch() at your own risk')\"",
    "node -e \"// const { chromium } = require('playwright'); chromium.launch()\nconsole.log(1)\"",
    // data: names of programs, columns, environments that nothing here starts
    "python3 - <<'PY'\nimport shutil\nfor p in ['scrot', 'xwd', 'xdotool', 'xdg-open']:\n    print(p, shutil.which(p))\nPY",
    "python3 - <<'PY'\nimport subprocess\ntools = ['xdg-open', 'gio']\nprint(subprocess.run(['dpkg', '-S', *tools], capture_output=True, text=True).stdout)\nPY",
    "python3 - <<'PY'\nimport json\nprint(json.dumps({'DISPLAY': ':0', 'WAYLAND_DISPLAY': 'wayland-0'}))\nPY",
    "python3 - <<'PY'\nexpected = {'DISPLAY': ':1'}\nDISPLAY = ':0'\nassert expected['DISPLAY'] != DISPLAY\nPY",
    "python3 - <<'PY'\nimport os\nif os.environ['DISPLAY'] == ':0':\n    print('the desktop')\nPY",
    "python3 - <<'PY'\nimport os, subprocess\nn = 418\nsubprocess.run(['xterm'], env={**os.environ, 'DISPLAY': f':{n}'})\nPY",
    "node -e \"const env = { DISPLAY: ':0' }; console.log(env)\"",
    "node -e \"if (process.env.DISPLAY === ':0') console.log('desktop')\"",
    // names many things have, standing alone, that the text does not take from where programs start
    "python3 - <<'PY'\ndef run(name):\n    print(name)\nrun('code')\ncall('snapshot')\nsystem('steam')\nPY",
    "node -e \"const { Command } = require('commander'); const program = new Command('code'); program.parse()\"",
    "node -e \"function exec(q) { return q } exec('xdg-open a.pdf'); spawn('scrot')\"",
    "node -e 'const $ = (q) => document.querySelector(q); $(\"xdg-open\")'",
    // the shell's own words: what is printed, searched for or listed is no option of a program that opens a window
    "echo xterm -display :0",
    "printf '%s\\n' -display :0",
    "grep -rn -e -display :0 notes.txt",
    "git log --grep -display",
    "docker exec box ls /usr/bin/Xvfb /usr/bin/xvfb-run",
    "docker run --rm img apt-get install -y xvfb",
    "docker run --rm img sh -c 'command -v Xvfb'",
    "tmux send-keys -t editor 'i' 'xdg-open is the opener' Escape",     // what is typed starts with no program's name
    "./scripts/watch build 'xdg-open docs'",
    "./script -c 'xvfb-run tests'",
    "./batch <<'EOF'\nxdg-open is one of the words this tool takes\nEOF",
    "npx playwright test --list",
    "npx playwright test --help",
    "playwright test --list",
  ]) allowed(cmd)
  for (const cmd of [
    // a browser the program does launch
    "python3 - <<'PY'\nfrom playwright.sync_api import sync_playwright\nwith sync_playwright() as p:\n    b = p.chromium.launch(headless=True)\nPY",
    "python3 - <<'PY'\nfrom selenium import webdriver\nfrom selenium.webdriver.chrome.options import Options\no = Options()\no.add_argument('--headless')\nd = webdriver.Chrome(options=o)\nPY",
    "python3 - <<'PY'\nimport undetected_chromedriver as uc\nd = uc.Chrome(headless=True)\nPY",
    "node -e \"const puppeteer = require('puppeteer'); (async () => { const b = await puppeteer.launch({ headless: true }) })()\"",
    "node --input-type=module -e \"import { firefox } from 'playwright'; const b = await firefox.launch()\"",
    "node -e \"const { Builder } = require('selenium-webdriver'); const chrome = require('selenium-webdriver/chrome'); new Builder().forBrowser('chrome').setChromeOptions(new chrome.Options().addArguments('--headless=new')).build()\"",
    // what the program does itself, in its code
    "python3 - <<'PY'\nimport os\nos.environ['DISPLAY'] = ':0'\nPY",
    "python3 - <<'PY'\nimport subprocess\ncmd = ['xvfb-run', '-a', 'pytest']\nsubprocess.run(cmd + ['-q'])\nPY",
    "python3 - <<'PY'\nfrom subprocess import run, call\ncall(['xdg-open', 'a.pdf'])\nPY",
    "python3 - <<'PY'\nimport os, subprocess\nsubprocess.Popen(['xterm'], env=dict(os.environ, DISPLAY=':0'))\nPY",
    "node -e \"const { exec } = require('child_process'); exec('xdg-open a.pdf')\"",
    "node -e \"require('child_process').spawn('xterm', { env: { ...process.env, DISPLAY: ':0' } })\"",
    "node -e \"import('robotjs').then((r) => r.typeString('hi'))\"",
    "node --input-type=module -e 'import { $ } from \"zx\"; await $`xdg-open a.pdf`'",
    "python3 -c 'import webbrowser; webbrowser.open(\"https://x.org\")'",
    "xterm -display :0",
    "docker run --rm img xvfb-run -a pytest",
    "watch -n 5 'xdg-open a.pdf'",
    "tmux send-keys -t main 'xdg-open /tmp/a.pdf' Enter",
    "tmux send-keys -t main 'xdg-open /tmp/a.pdf' C-m",
    "screen -S s -X stuff 'xdg-open a.pdf^M'",
    // taken back in round 2 (each was a way round a refusal): typing without its Enter (the Enter can come in a call of its
    // own), DISPLAY read from an input that is not known (it is in the environment: what is read reaches every program
    // after), the word webbrowser in python -c (0.9.15 refused it wherever it stood)
    "tmux send-keys -t main 'xdg-open /tmp/a.pdf'",
    "screen -S s -X stuff 'xdg-open is typed, not entered'",
    "while read DISPLAY rest; do echo \"$rest\"; done < displays.txt",
    "python3 -c \"print('import webbrowser')\"",
    "npx playwright test",
  ]) refused(cmd)
})

test("Codex on #76, round 2: what 0.9.15 refused is still refused through every rule this round relaxed", () => {
  // Each relaxation of this round (a variable read as the program it holds, scripts on the disk, printf's output, typing
  // sent to tmux, inline programs read for what they do) taken as an adversary would: the commands that must not pass.
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-still-"))
  writeFileSync(path.join(dir, "var.sh"), "#!/bin/sh\nc=\"env DISPLAY=:0 gimp\"\n$c a.png\n")
  writeFileSync(path.join(dir, "use.sh"), "#!/bin/sh\n$C a.pdf\n")
  writeFileSync(path.join(dir, "bad.sh"), "#!/bin/sh\nxdg-open report.pdf\n")
  const stillRefused = [
    // a variable that holds a wrapper and its command, several words, or the program
    'C="env DISPLAY=:0 gimp"; $C',
    'C="env DISPLAY=:0 gimp a.png"; ${C}',
    "C='nice -n 5 xvfb-run -a ./app'; $C",
    'C="sudo -u someone Xvfb :5"; $C',
    'C="timeout 30 chromium --headless about:blank"; $C',
    'C="bash -c xdg-open"; $C a.pdf',
    "C=\"sh -c 'xdg-open a.pdf'\"; $C",
    'export C="env DISPLAY=:1 xterm"; timeout 5 $C',
    'C="DISPLAY=:0 xterm"; $C',
    'C="systemd-run --user gimp"; $C a.png',
    'C=ls; C="env DISPLAY=:0 gimp"; $C',
    "G=gnome-terminal; $G -- htop",
    "E=emulator; $E -avd x -no-window",
    "B=blender; $B -b a.blend",
    "c=xdg-open; d=c; ${!d} a.pdf",
    // set again where the check does not follow
    "P=emulator; printf -vP xdg-open; $P a.pdf",
    "P=emulator; printf -v P xdg-open; $P a.pdf",
    "P=emulator; read -r P <<< xdg-open; $P a.pdf",
    "P=emulator; source ./unknown.sh; $P a.pdf",
    "P=emulator; . ./unknown.sh; $P a.pdf",
    "P=emulator; eval \"P=$(echo xdg-open)\"; $P a.pdf",
    "P=emulator; trap 'P=xdg-open' DEBUG; $P a.pdf",
    "P=emulator; f() { P=xdg-open; }; f; $P a.pdf",
    // the folder in a variable
    "D=/usr/bin; $D/xdg-open a.pdf",
    "c=code; D=/usr/bin; $D/gnome-terminal",
    "D=/usr/bin; ${D}/nautilus .",
    // a script on the disk
    `bash ${dir}/var.sh`,
    `export C=xdg-open; bash ${dir}/use.sh`,
    `bash -n +n ${dir}/bad.sh`,
    `bash -o noexec +o noexec ${dir}/bad.sh`,
    `bash -n ${dir}/bad.sh; bash ${dir}/bad.sh`,
    // printf with its format applied
    "printf '%s\\n' 'chromium --headless' | sh",
    "printf 'xdg-open %s\\n' a.pdf b.pdf | sh",
    "printf '%s %s\\n' xdg-open a.pdf | bash",
    "printf '%b' 'xdg-open a.pdf\\n' | sh",
    "printf 'echo hi\\nxvfb-run -a ./app\\n' | sh",
    "printf '%s\\n' 'echo hi' 'Xvfb :99' | sh",
    "printf '%-10s %s\\n' xdg-open a.pdf | sh",
    "printf '%cdg-open a.pdf\\n' x | sh",
    // typing sent to a shell elsewhere, with its Enter in a command of its own
    "tmux send-keys -t main 'xdg-open /tmp/a.pdf'; tmux send-keys -t main Enter",
    "tmux send-keys -t main 'DISPLAY=:0 xterm'",
    "screen -S s -X stuff 'xdg-open a.pdf'",
    "/usr/bin/tmux new -d 'xvfb-run -a ./app'",
    // DISPLAY changed where it is no assignment
    "read DISPLAY < /tmp/display; xterm",
    "for DISPLAY in :0 :1; do xterm & done",
    "find . -name x -exec xterm -display :0 ';'",
    // an inline program that starts something through another name
    "python3 - <<'PY'\nfrom subprocess import run as r\nr(['xdg-open', 'a.pdf'])\nPY",
    "python3 - <<'PY'\nfrom subprocess import *\ncall(['xdg-open', 'a.pdf'])\nPY",
    "python3 - <<'PY'\nimport subprocess\ns = subprocess\ns.run(['xvfb-run', '-a', './app'])\nPY",
    "python3 - <<'PY'\nimport os as o\no.system('xdg-open a.pdf')\nPY",
    "python3 -c \"__import__('os').system('xdg-open a.pdf')\"",
    "python3 -c \"__import__('subprocess').run(['xvfb-run', '-a', './app'])\"",
    "python3 - <<'PY'\nimport importlib\nimportlib.import_module('pyautogui').screenshot('/tmp/a.png')\nPY",
    "python3 - <<'PY'\nw = __import__('webbrowser')\nw.open('https://example.com')\nPY",
    "python3 - <<'PY'\nexec('''\nimport pyautogui\npyautogui.click(1, 2)\n''')\nPY",
    "python3 - <<'PY'\nexec(\"import os\\nos.system('xdg-open a.pdf')\")\nPY",
    "python3 - <<'PY'\neval(\"__import__('os').system('xdg-open a.pdf')\")\nPY",
    "python3 - <<'PY'\nimport os\nos.environ.update({'DISPLAY': ':0'})\nimport tkinter\nPY",
    "python3 - <<'PY'\nimport os\nos.environ.update(DISPLAY=':0')\nPY",
    "python3 - <<'PY'\nimport subprocess\ncmd = ['xvfb-run', '-a', 'pytest']\nsubprocess.run([*cmd])\nPY",
    "python3 - <<'PY'\nimport shlex, subprocess\nsubprocess.run(shlex.split('xvfb-run -a pytest'))\nPY",
    "python3 - <<'PY'\nimport ctypes\nx = ctypes.CDLL('libX11.so.6')\nimg = x.XGetImage(d, root, 0, 0, 100, 100, 0xffffffff, 2)\nPY",
    "python3 - <<'PY'\nfrom playwright.sync_api import sync_playwright as sp\nwith sp() as p:\n    launch = p.chromium.launch\n    b = p.chromium.launch()\nPY",
    "python3 - <<'PY'\nimport subprocess\nrun = subprocess.run\nrun(['xdg-open', 'a.pdf'])\nPY",
    "python3 - <<'PY'\nimport subprocess\ngetattr(subprocess, 'run')(['xvfb-run', '-a', './app'])\nPY",
    "python3 - <<'PY'\nimport subprocess\ncmd = ('xvfb-run', '-a', 'pytest')\nsubprocess.run(cmd)\nPY",
    "python3 - <<'PY'\nimport subprocess\ncmd = 'xvfb-run -a pytest'\nsubprocess.run(cmd, shell=True)\nPY",
    "python3 - <<'PY'\nimport os\nd = ':0'\nos.environ['DISPLAY'] = d\nPY",
    "python3 - <<'PY'\nimport os\nos.environ |= {'DISPLAY': ':0'}\nPY",
    "python3 - <<'PY'\nimport os\nos.environ.__setitem__('DISPLAY', ':0')\nPY",
    "node -e 'const sh = require(\"child_process\").execSync; sh(\"xdg-open a.pdf\")'",
    "node -e 'const run = require(\"child_process\").exec; run(\"xdg-open a.pdf\")'",
    "node -e 'const { exec: e } = require(\"child_process\"); e(\"xdg-open a.pdf\")'",
    "node --input-type=module -e 'import { spawn as s } from \"node:child_process\"; s(\"xvfb-run\", [\"-a\", \"./app\"])'",
    "node -e 'eval(\"require(\\\"child_process\\\").exec(\\\"xdg-open a.pdf\\\")\")'",
    "node -e 'Object.assign(process.env, { DISPLAY: \":0\" })'",
    "node -e 'const { spawn } = require(\"child_process\"); const cmd = [\"xvfb-run\", \"-a\", \"./app\"]; spawn(...cmd)'",
    "node -e 'eval(\"require(\\\"robotjs\\\").typeString(\\\"x\\\")\")'",
  ]
  const stillAllowed = [
    // Codex round 2: printf only prints what its format makes of its arguments
    "printf 'echo %s\\n' 'chromium --headless' | sh",
    "printf 'echo %s %s\\n' xdg-open a.pdf | sh",
    "printf '# %s\\n' 'Xvfb :99' 'xvfb-run x' | bash",
    "printf '%(%F)T\\n' -1 | sh",                                // a directive not read here: unknown output, not judged
    // inline programs: what looks like the cases above and starts nothing
    "python3 - <<'PY'\nimport os\nd = os.environ.get('DISPLAY', ':0')\nprint(d)\nPY",
    "python3 - <<'PY'\nimport subprocess\ncwd = '/tmp/xdg-open-test'\nsubprocess.run(['ls'], cwd=cwd)\nPY",
    "python3 - <<'PY'\nimport subprocess\nname = 'xdg-open'\nsubprocess.run(['dpkg', '-S', name])\nPY",
    // one value, set in the forms read: the command the variable holds, with its wrapper
    'C="env LC_ALL=C sort"; $C names.txt',
    'C="nice -n 5 make -j8"; $C test',
    'C="timeout 30"; $C make test',
    "E=~/Android/Sdk/emulator/emulator; $E -list-avds",
    'C="env DISPLAY=:418 xterm"; $C',
    "D=/usr/bin; $D/python3 -V",
    "D=./tools; $D/snapshot --list",
    `bash -n ${dir}/bad.sh`,
  ]
  for (const cmd of stillRefused) refused(cmd)
  for (const cmd of stillAllowed) allowed(cmd)
  // the reason is the program's own, not only "a variable": the words were read as the command they are
  assert.match(outOfSight('C="env DISPLAY=:0 gimp"; $C'), /DISPLAY=:0/)
  assert.match(outOfSight("C='nice -n 5 xvfb-run -a ./app'; $C"), /xvfb-run/)
  const [, env] = commands("X=1; printf 'echo %s\\n' 'chromium --headless' | sh").filter((c) => c.name)
  assert.equal(env.name, "sh")
})

test("Codex on #76, round 3: a relative script is the one in the directory the command has gone to", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-cd-"))
  mkdirSync(path.join(dir, "sub"))
  mkdirSync(path.join(dir, "bad"))
  writeFileSync(path.join(dir, "run.sh"), "chromium --headless about:blank\n")
  writeFileSync(path.join(dir, "sub", "run.sh"), "echo harmless\n")
  writeFileSync(path.join(dir, "bad", "run.sh"), "xdg-open a.pdf\n")
  writeFileSync(path.join(dir, "ok.sh"), "echo fine\n")
  const judged = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { cwd: dir })
  for (const cmd of [
    "cd sub && bash run.sh",                               // Codex's case: the harmless one is what runs
    "cd sub; bash run.sh",
    "cd ./sub && sh ./run.sh",
    `cd ${dir}/sub && bash run.sh`,
    "pushd sub && bash run.sh",
    "(cd sub && bash run.sh)",
    "(cd bad); bash ok.sh",
    "cd bad && cd ../sub && bash run.sh",
    "cd sub && source run.sh",
    "bash -c 'cd sub && bash run.sh'",
    "cd sub && cat run.sh | sh",
    // where the command is cannot be told: no file on the disk is taken for the one it runs
    "cd \"$TARGET\" && bash run.sh",
    "cd - && bash run.sh",
    "cd sub && popd; bash run.sh",
    "true && cd sub; bash run.sh",
    "if [ -d sub ]; then cd sub; fi; bash run.sh",
    "for d in sub bad; do cd $d; done; bash run.sh",
  ]) assert.equal(judged(cmd), null, cmd)
  for (const cmd of [
    "bash run.sh",
    "cd bad && bash run.sh",                               // the reverse case: the script it does run
    "cd sub && cd ../bad && bash run.sh",
    "cd sub; cd ..; bash run.sh",
    "cd sub && bash ../run.sh",
    "(cd sub && bash run.sh); bash run.sh",                // the subshell's change ends with it
    "(cd bad; bash run.sh)",
    "{ cd bad; }; bash run.sh",                            // a group's is the shell's own
    "cd bad || exit 1; . ./run.sh",
    `cd /tmp && bash ${dir}/run.sh`,
    "bash -c 'cd bad && bash run.sh'",
    "cd sub && cat > mine.sh <<'EOF'\nXvfb :99\nEOF\nbash mine.sh",         // written and run in the same place
    "cd \"$TARGET\" && echo 'xvfb-run -a ./app' > mine.sh && sh mine.sh",
  ]) assert.match(judged(cmd) ?? "", /^Out of sight: /, cmd)
  // a file the text wrote in one place is not the one it runs in another
  assert.equal(judged("echo 'xvfb-run -a ./app' > mine.sh; cd sub; bash mine.sh"), null)
  // cd with no word goes home
  assert.equal(judged("cd && bash run.sh"), null)
})

test("Codex on #76, round 3: a program in a string counts when it is run, not when it is only made", () => {
  for (const cmd of [
    "python3 -c 'compile(\"import pyautogui\", \"generated.py\", \"exec\"); print(\"valid\")'",       // Codex's case
    "python3 - <<'PY'\nimport ast\ncode = compile('import os\\nos.system(\"xdg-open a.pdf\")', 'g.py', 'exec')\nprint(code.co_names)\nPY",
    "python3 - <<'PY'\nsrc = 'import pyautogui'\ntree = compile(src, 'g.py', 'exec', flags=1024)\nprint(tree)\nPY",
    "node -e 'const f = new Function(\"require(\\\"child_process\\\").exec(\\\"xdg-open a.pdf\\\")\"); console.log(typeof f)'",
    "node -e 'new Function(\"return require(\\\"robotjs\\\")\"); console.log(1)'",
    "node -e 'const src = \"require(\\\"robotjs\\\")\"; console.log(src.length)'",
  ]) allowed(cmd)
  for (const cmd of [
    "python3 -c 'exec(compile(\"import pyautogui\", \"generated.py\", \"exec\"))'",
    "python3 - <<'PY'\ncode = compile('import os\\nos.system(\"xdg-open a.pdf\")', 'g.py', 'exec')\nexec(code)\nPY",
    "python3 - <<'PY'\nsrc = 'import pyautogui'\nexec(src)\nPY",
    "python3 - <<'PY'\nsrc = \"__import__('os').system('xdg-open a.pdf')\"\nprint(eval(src))\nPY",
    "python3 - <<'PY'\nexec('''\nimport pyautogui\n''')\nPY",
    "node -e 'new Function(\"require(\\\"child_process\\\").exec(\\\"xdg-open a.pdf\\\")\")()'",
    "node -e '(new Function(\"require(\\\"child_process\\\").exec(\\\"xdg-open a.pdf\\\")\"))()'",
    "node -e 'const f = new Function(\"require(\\\"child_process\\\").exec(\\\"xdg-open a.pdf\\\")\"); f()'",
    "node -e 'const f = Function(\"x\", \"require(\\\"robotjs\\\").typeString(x)\"); f.call(null, \"hi\")'",
    "node -e 'const src = \"require(\\\"child_process\\\").exec(\\\"xdg-open a.pdf\\\")\"; eval(src)'",
  ]) refused(cmd)
})

test("Codex on #76, round 3: a desktop tool call is told to the feed before it runs and after it returned", async () => {
  const asked = []
  const ask = async (request, socket, waitMs) => { asked.push([request, waitMs]); return { ok: true, awake: true, waited: 0.2 } }
  const look = { tool: "desktop_look", sessionID: "ses_abc12345", id: "call_look", input: {} }
  assert.deepEqual(await desktopBefore(look, { ask }), { ok: true, awake: true, waited: 0.2 })
  assert.deepEqual(asked.pop(), [{ op: "desktop_wake", call: "call_look", session: "ses_abc12345", tool: "desktop_look", wait: 8 }, 9500])
  const prefixed = { tool: "mcp__desktop__desktop_act", sessionID: "ses_abc12345", id: "call_act", input: {} }
  await desktopBefore(prefixed, { ask })
  assert.deepEqual(asked.pop()[0], { op: "desktop_wake", call: "call_act", session: "ses_abc12345", tool: "desktop_act", wait: 8 })
  await desktopAfter({ ...look, status: "completed", result: { content: "x" } }, { ask })
  assert.deepEqual(asked.pop(), [{ op: "desktop_done", call: "call_look", session: "ses_abc12345", tool: "desktop_look" }, 1500])
  await desktopAfter({ ...prefixed, status: "error", error: new Error("refused") }, { ask })
  assert.equal(asked.pop()[0].op, "desktop_done")
  assert.equal(desktopOpen(), 0)
  // any other tool: nothing is asked
  for (const tool of ["bash", "shell", "panel", "web_open", "desktop_looks", "undesktop_act", "read"]) {
    assert.equal(await desktopBefore({ tool, sessionID: "ses_abc12345" }, { ask }), null, tool)
    assert.equal(await desktopAfter({ tool, sessionID: "ses_abc12345" }, { ask }), null, tool)
  }
  assert.equal(asked.length, 0)
  // no feed (the agent screen is down): the call goes on at once
  const none = path.join(mkdtempSync(path.join(os.tmpdir(), "in-sight-nofeed-")), "feed.sock")
  const began = Date.now()
  assert.equal(await desktopBefore(look, { socket: none }), null)
  assert.ok(Date.now() - began < 1000)
  await desktopAfter(look, { socket: none })
  // the hooks the plugin registers do both: a shell call is still judged, a desktop call is announced
  const hooks = {}
  await plugin.setup({ tool: { hook: async (name, callback) => { hooks[name] = callback; return { dispose: async () => {} } } }, shell: { hook: async () => ({ dispose: async () => {} }) } })
  await assert.rejects(hooks["execute.before"]({ tool: "bash", input: { command: "xvfb-run x" } }), /Out of sight/)
  await hooks["execute.before"]({ tool: "desktop_look", sessionID: "ses_abc12345", input: {} })       // (no feed in the test: goes on)
  await hooks["execute.after"]({ tool: "desktop_look", sessionID: "ses_abc12345", status: "completed", result: { content: "x" } })
  assert.equal(desktopOpen(), 0)
})

test("Codex on #76, round 4: what echo writes is what the shell that runs it makes of it", () => {
  const by = (shell) => (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell })
  const bash = by("/usr/bin/bash"), dash = by("/usr/bin/dash"), zsh = by("/usr/bin/zsh"), unknown = (cmd) => outOfSight(cmd)
  // Codex's case: -E (and bash's default) leaves the backslash as it is: one line, an echo
  for (const cmd of [
    "echo -E 'echo foo\\nchromium --headless' | bash",
    "echo 'echo foo\\nchromium --headless' | bash",
    "echo -n 'echo foo\\nchromium --headless' | bash",
    "echo -eE 'echo foo\\nchromium --headless' | bash",              // the last of -e / -E counts
    "/bin/echo 'echo foo\\nchromium --headless' | sh",
    "echo \"echo foo\\nchromium --headless\" | bash",                 // inside double quotes too: a backslash and an n
    "echo 'echo a\\\\nxdg-open b' | bash",
  ]) assert.equal(bash(cmd), null, cmd)
  // with -e, in sh (dash) always, in zsh unless -E: two lines, the second a command
  for (const [judge, cmd] of [
    [bash, "echo -e 'echo foo\\nchromium --headless' | bash"],
    [bash, "echo -ne 'echo foo\\nchromium --headless' | bash"],
    [bash, "echo -E -e 'echo foo\\nchromium --headless' | sh"],
    [bash, "echo -e \"echo foo\\nxdg-open a.pdf\" | sh"],
    [bash, "/bin/echo -e 'echo foo\\nxdg-open a.pdf' | sh"],
    [bash, "echo -e 'echo foo\\x0axdg-open a.pdf' | sh"],
    [bash, "echo -e 'echo foo\\012xdg-open a.pdf' | sh"],
    [bash, "echo $'echo foo\\nxdg-open a.pdf' | sh"],                 // the shell makes $'…' itself
    [bash, "bash <<< $'echo foo\\nxdg-open a.pdf'"],
    [dash, "echo 'echo foo\\nchromium --headless' | sh"],
    [dash, "echo -n 'echo foo\\nxdg-open a.pdf' | sh"],
    [zsh, "echo 'echo foo\\nxdg-open a.pdf' | sh"],
    [bash, "sh -c \"echo 'echo foo\\\\nxdg-open a.pdf' | sh\""],      // the echo is run by the sh that -c starts
    [bash, "echo 'xdg-open a.pdf' | sh"],                              // no backslash: the same in every shell
    [unknown, "echo 'xdg-open a.pdf' | sh"],
    [unknown, "echo -n 'xdg-open a.pdf' | sh"],
    [unknown, "bash -c 'echo -e \"echo foo\\\\nxdg-open a.pdf\" | sh'"],   // bash -c says which shell runs the echo
    [unknown, "echo $'echo foo\\nxdg-open a.pdf' | sh"],
  ]) assert.match(judge(cmd) ?? "", /^Out of sight: /, cmd)
  for (const [judge, cmd] of [
    [zsh, "echo -E 'echo foo\\nxdg-open a.pdf' | sh"],
    [dash, "echo 'echo a\\\\nxdg-open b' | sh"],                       // \\ is a backslash, then an n
    [bash, "echo -e 'echo foo\\cxdg-open a.pdf' | sh"],                // \c ends the output
    [bash, "shopt -s xpg_echo; echo 'echo foo\\nmake' | bash"],
    // which shell runs the echo is not known (the tool call's own check): a backslash, -e or -E make what it writes
    // unknown, not judged there; the shell hook, which knows the shell, judges it
    [unknown, "echo 'echo foo\\nchromium --headless' | bash"],
    [unknown, "echo -e 'echo foo\\nchromium --headless' | bash"],
    [unknown, "echo -E 'echo foo\\nchromium --headless' | bash"],
  ]) assert.equal(judge(cmd), null, cmd)
})

test("round 4, the same class: what printf, read, cat and a file written in pieces give is made as the builtin makes it", async () => {
  const bash = (cmd, more = {}) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", ...more })
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-builtins-"))
  writeFileSync(path.join(dir, "run.sh"), "xdg-open a.pdf\n")
  writeFileSync(path.join(dir, "fine.sh"), "echo fine\n")
  for (const cmd of [
    // printf -v DISPLAY: its format applied
    "printf -v DISPLAY '%s' ':0'; xterm",
    "printf -v DISPLAY ':%d' 0; xterm",
    "printf -vDISPLAY ':0'; xterm",
    // read: the field at DISPLAY's place among the names
    "read A DISPLAY <<< 'x :0'; xterm",
    "read DISPLAY REST <<< ':0 and more'; xterm",
    "read -r DISPLAY <<< ':0'; xterm",
    "read -d , DISPLAY <<< ':418,:0'; xterm",                        // cut another way: not known
    "read DISPLAY < /tmp/display; xterm",
    // a file added to keeps what it had
    "echo 'echo done' >> run.sh; bash run.sh",
    "echo 'echo one' > mine.sh; echo 'xvfb-run -a ./app' >> mine.sh; echo 'echo three' >> mine.sh; sh mine.sh",
    "echo 'echo one' > mine.sh; echo 'Xvfb :99' | tee -a mine.sh; sh mine.sh",
    "printf 'xdg-open %s\\n' a.pdf >> fine.sh; bash fine.sh",
    // the input named as a file
    "bash /dev/stdin <<'EOF'\nxdg-open a.pdf\nEOF",
    "echo 'xdg-open a.pdf' | bash /dev/fd/0",
    // cat's input as it is
    "cat - <<'EOF' | sh\nxdg-open a.pdf\nEOF",
  ]) assert.match(bash(cmd, { cwd: dir }) ?? "", /^Out of sight: /, cmd)
  for (const cmd of [
    `printf -v DISPLAY '%s' '${AGENT_DISPLAY}'; xterm`,
    `read A DISPLAY <<< ':0 ${AGENT_DISPLAY}'; xterm`,               // DISPLAY gets the second field
    `read DISPLAY REST <<< '${AGENT_DISPLAY} :0'; xterm`,
    "read NAME VALUE <<< 'DISPLAY :0'; echo $NAME",                   // a word DISPLAY that is read is no variable set
    "echo 'echo done' >> fine.sh; bash fine.sh",
    "echo 'echo one' > mine.sh; echo 'echo two' >> mine.sh; sh mine.sh",
    // written with something this cannot tell: no longer the file that was on the disk, and not judged by it
    "make-script > run.sh; bash run.sh",
    "sed 's/xdg-open/echo/' run.sh > next.sh; bash next.sh",
    // cat with options does not give the text as it is (-n numbers the lines: no line is a command any more)
    "cat -n run.sh | sh",
    "printf '%s\\n' 'echo -e a\\nb' | bash",                          // %s leaves the backslash; the inner echo is bash's
  ]) assert.equal(bash(cmd, { cwd: dir }), null, cmd)
  // the shell hook passes the shell that runs the command: there Codex's case passes and its -e twin is refused
  const screen = () => ({ DISPLAY: AGENT_DISPLAY })
  const run = (command, shell) => before({ command, shell, cwd: dir, env: { OPENCODE_SESSION_ID: "ses_abc12345" } }, { screen, shims: () => null })
  assert.equal((await run("echo -E 'echo foo\\nchromium --headless' | bash", "/usr/bin/bash")).touched, true)
  assert.equal((await run("echo 'echo foo\\nchromium --headless' | bash", "/bin/bash")).touched, true)
  await assert.rejects(run("echo -e 'echo foo\\nchromium --headless' | bash", "/usr/bin/bash"), /Out of sight/)
  await assert.rejects(run("echo 'echo foo\\nchromium --headless' | sh", "/usr/bin/dash"), /Out of sight/)
  // the words of a double-quoted string keep their backslashes, as the shell keeps them
  const [first] = commands('grep -E "a\\.b|\\d+" "C:\\\\dir" "say \\"hi\\" \\$x"')
  assert.deepEqual(first.argv, ["grep", "-E", "a\\.b|\\d+", "C:\\dir", 'say "hi" $x'])
  assert.deepEqual(commands("printf $'a\\tb\\x41\\101' $\"plain\"")[0].argv, ["printf", "a\tbAA", "plain"])
})

test("Codex on #76, round 4: each desktop tool call has its own word, told again while it is open", async () => {
  const asked = []
  const ask = async (request, socket, waitMs) => { asked.push(request); return { ok: true, awake: true, open: 1 } }
  const act = { tool: "desktop_act", sessionID: "ses_abc12345", executionID: "exec-act-1", id: "call_1", input: {} }
  const look = { tool: "desktop_look", sessionID: "ses_abc12345", executionID: "exec-look-2", id: "call_2", input: {} }
  assert.equal(desktopOpen(), 0)
  await desktopBefore(act, { ask, renewMs: 25 })
  await desktopBefore(look, { ask, renewMs: 25 })
  assert.deepEqual(asked.splice(0).map((r) => [r.op, r.call, r.tool, r.wait]), [["desktop_wake", "exec-act-1", "desktop_act", 8], ["desktop_wake", "exec-look-2", "desktop_look", 8]])
  assert.equal(desktopOpen(), 2)
  // the quick one returns: only its own call is ended, and only the other is told again
  await desktopAfter({ ...look, status: "completed", result: { content: "x" } }, { ask })
  assert.deepEqual(asked.splice(0).filter((r) => r.op === "desktop_done").map((r) => r.call), ["exec-look-2"])
  assert.equal(desktopOpen(), 1)
  await new Promise((resolve) => setTimeout(resolve, 140))
  const renewals = asked.splice(0)
  assert.ok(renewals.length >= 3, `told again while it is open: ${renewals.length}`)
  assert.ok(renewals.every((r) => r.op === "desktop_wake" && r.call === "exec-act-1" && r.renew === true && r.wait === 0), JSON.stringify(renewals[0]))
  await desktopAfter({ ...act, status: "error", error: new Error("declined") }, { ask })
  assert.deepEqual(asked.splice(0).map((r) => [r.op, r.call]), [["desktop_done", "exec-act-1"]])
  assert.equal(desktopOpen(), 0)
  await new Promise((resolve) => setTimeout(resolve, 80))
  assert.equal(asked.length, 0, "nothing is told of a call that returned")
  // a call whose after hook never comes is told again for a bounded time only
  await desktopBefore({ ...act, executionID: "exec-lost" }, { ask, renewMs: 20, mostMs: 70 })
  await new Promise((resolve) => setTimeout(resolve, 220))
  const lost = asked.splice(0).filter((r) => r.renew)
  assert.ok(lost.length >= 1 && lost.length <= 4, `renewed ${lost.length} times, then given up`)
  assert.equal(desktopOpen(), 0)
  // without an id from the host: a number of its own, found again by session and tool
  const bare = { tool: "desktop_act", sessionID: "ses_abc12345", input: {} }
  await desktopBefore(bare, { ask, renewMs: 10_000 })
  await desktopBefore(bare, { ask, renewMs: 10_000 })
  const [one, two] = asked.splice(0).map((r) => r.call)
  assert.notEqual(one, two)
  await desktopAfter(bare, { ask })
  await desktopAfter(bare, { ask })
  assert.deepEqual(asked.splice(0).map((r) => r.call), [one, two])
  assert.equal(desktopOpen(), 0)
})

test("Codex on #76, round 5: pieces are joined as the bytes their producers write, and a name in pieces is the name", () => {
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash" })
  const pieced = [
    // Codex's case and its kin: the file is the pieces, byte after byte
    "printf 'gim' > /tmp/run.sh; printf 'p -i' >> /tmp/run.sh; bash /tmp/run.sh",
    "printf 'xdg-' > /tmp/run.sh; printf 'open a.pdf\\n' >> /tmp/run.sh; bash /tmp/run.sh",
    "echo -n 'xvfb' > run.sh; echo '-run -a ./app' >> run.sh; sh run.sh",
    "echo -n 'chromium ' > run.sh; echo -n '--head' >> run.sh; echo 'less about:blank' >> run.sh; bash run.sh",
    "printf 'xdg-' > run.sh; echo 'open a.pdf' | tee -a run.sh; bash run.sh",
    "printf '%s' xdg- > run.sh; printf '%s\\n' open\\ a.pdf >> run.sh; bash run.sh",
    "printf 'emulator -avd x ' > run.sh; cat >> run.sh <<'EOF'\n-no-window\nEOF\nbash run.sh",
    "printf 'gim' > a.txt; printf 'p -i\\n' > b.txt; cat a.txt b.txt | sh",
    "printf 'gim' > a.txt; cat a.txt - <<< 'p -i' | sh",
    "echo -n xdg- | cat > run.sh; echo 'open a.pdf' >> run.sh; . ./run.sh",
    // one line made of pieces, fed to a shell
    "printf '%s%s\\n' xdg- open | sh",
    "printf 'xdg-%s a.pdf\\n' open | sh",
    "echo -n 'xdg-open a.pdf' | sh",
    // a variable put together from pieces
    "a=gim; a+=p; $a -i",
    "a=gim; a+=p; \"$a\" -i",
    "a=xdg; a+=-open; $a a.pdf",
    "a=gim; a=${a}p; $a -i",
    "a=gim; b=p; c=$a$b; $c -i",
    "a=gim; b=p; c=\"${a}${b}\"; $c -i",
    "a=xvfb; b=-run; c=$a$b; $c -a ./app",
    "export a=xdg-; a+=open; $a a.pdf",
    "DISPLAY=:41; DISPLAY+=9; xterm",
    // a program's name in pieces by other means
    "a=gim; b=p; $a$b -i",
    "a=gim; b=p; ${a}${b} -i",
    "\"gi\"\"mp\" -i",
    "'gi''mp' -i",
    "gi\\mp -i",
    "g$(echo im)p -i",
    "g`echo im`p -i",
    "$'gi\\x6dp' -i",
    "gi\"\"mp -i",
    "xdg-\"open\" a.pdf",
    "x\\dg-open a.pdf",
    "a=xdg; b=open; $a-$b a.pdf",
    "xd$(echo g-o)pen a.pdf",
  ]
  const harmless = [
    // harmless scripts put together in pieces are the harmless scripts they are
    "printf 'ec' > run.sh; printf 'ho xdg-open is a word\\n' >> run.sh; bash run.sh",
    "printf 'echo gim' > run.sh; printf 'p\\n' >> run.sh; bash run.sh",
    "echo -n 'echo ' > run.sh; echo 'chromium --headless' >> run.sh; sh run.sh",
    "printf '# xvfb-run ' > run.sh; echo 'is not used here' >> run.sh; echo 'make test' >> run.sh; bash run.sh",
    "printf 'echo one\\n' > run.sh; printf 'echo two\\n' >> run.sh; bash run.sh",
    "printf 'ls ' > a.txt; printf 'xdg-open\\n' > b.txt; cat a.txt b.txt | sh",                      // ls xdg-open: a file's name
    "printf 'echo %s' xdg- | sh",
    "a=ech; a+=o; $a gimp -i",
    "a=mak; b=e; c=$a$b; $c test",
    "a=gi; b=t; $a$b status",
    "g$(echo i)t status",
    "PATH+=:/opt/tools/bin; make test",
    "CFLAGS+=' -O2' make",
  ]
  for (const cmd of pieced) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of harmless) assert.equal(bash(cmd), null, cmd)
  assert.match(bash("printf 'gim' > /tmp/run.sh; printf 'p -i' >> /tmp/run.sh; bash /tmp/run.sh"), /GIMP without its interface/)
  // a name made of two variables is read as the word they make, wrapper and all
  assert.match(bash("a=time; b=out; $a$b 30 xvfb-run -a ./app"), /xvfb-run/)
  assert.match(bash("a=su; b=do; $a$b -u someone Xvfb :5"), /Xvfb/)
  assert.equal(bash("a=time; b=out; $a$b 30 make test"), null)
  // what a group, a loop or a subshell writes into a file is not told: the file is then not the one on the disk either
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-pieces-"))
  writeFileSync(path.join(dir, "run.sh"), "xdg-open a.pdf\n")
  const there = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", cwd: dir })
  assert.match(there("bash run.sh") ?? "", /xdg-open/)
  assert.equal(there("{ echo 'echo one'; echo 'echo two'; } > run.sh; bash run.sh"), null)
  assert.equal(there("for n in 1 2; do echo \"echo $n\"; done > run.sh; bash run.sh"), null)
  assert.match(there("{ echo 'echo one'; } >> run.sh; bash run.sh") ?? "", /xdg-open/)        // added to: what was there still runs
  // the bytes: echo ends its line, echo -n and printf do not; a here-document's lines each end with a newline; a here-string too
  const fed = (cmd) => commands(cmd, 0, undefined, 0).find((c) => c.name === "sh")?.fed
  assert.equal(fed("echo a b | sh"), "a b\n")
  assert.equal(fed("echo -n a b | sh"), "a b")
  assert.equal(fed("printf 'a b' | sh"), "a b")
  assert.equal(fed("printf '%s\\n' a b | sh"), "a\nb\n")
  assert.equal(fed("sh <<'EOF'\na\nb\nEOF"), "a\nb\n")
  assert.equal(fed("sh <<< 'a b'"), "a b\n")
  assert.equal(fed("sh <<'ONE' <<'TWO'\nfirst\nONE\nsecond\nTWO"), "second\n")                // the last input is the one read
})

test("Codex on #76, round 6: a carrier's own options only are its; what a pipe passes on is what reaches it", () => {
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash" })
  const refused = [
    // watch and tmux keep the options of the command they run
    "watch -n 1 gimp -i", "watch -n1 blender -b scene.blend", "watch --interval=2 -d gimp -i", "watch -n 1 -- blender -b a.blend",
    "tmux new-session -d gimp -i", "tmux new -s work -d blender -b a.blend", "tmux new-window -t x blender -b a.blend",
    // output that still reaches the pipe: stderr written into a file, tee, the output sent to stderr is not judged
    "printf 'gimp -i' 2>/tmp/err | bash", "printf 'gimp -i' 2>/dev/null | bash", "echo gimp -i 2>>/tmp/e | sh",
    "printf 'gimp -i' | tee /tmp/notes | bash", "printf 'gimp -i' | tee -a /tmp/notes | sh",
  ]
  const allowed = [
    "watch -n 1 df -h", "watch -n 5 'nvidia-smi --query-gpu=temperature.gpu --format=csv'", "tmux new-session -d htop",
    // the output written into a file: the shell after the pipe reads nothing
    "printf 'gimp -i' > /tmp/notes | bash", "printf 'gimp -i' 1>/tmp/notes | bash", "printf 'gimp -i' >> /tmp/notes | bash",
    "printf 'gimp -i' 2>&1 >/tmp/notes | bash", "{ printf 'gimp -i'; } > /tmp/notes | bash",
    "printf 'gimp -i' | tee /tmp/notes > /dev/null | bash",
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
  // the descriptor written before a redirection is no word of the command
  assert.deepEqual(commands("ls -l 2>/dev/null", 0, undefined, 0)[0].argv, ["ls", "-l"])
  assert.deepEqual(commands("ls -l 2 >out", 0, undefined, 0)[0].argv, ["ls", "-l", "2"])
})

test("Codex on #76, round 7: each browser launch by its own options; exec's arguments; a file is what its descriptor writes", () => {
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash" })
  const PW = "from playwright.sync_api import sync_playwright; p = sync_playwright().start(); "
  const refused = [
    `python3 -c '${PW}visible = p.chromium.launch(headless=False); hidden = p.chromium.launch(headless=True)'`,
    `python3 -c '${PW}visible = p.chromium.launch(headless=False); hidden = p.chromium.launch()'`,
    `python3 -c '${PW}a = p.chromium.launch()'`,
    `node -e 'const { chromium } = require("playwright"); (async () => { const a = await chromium.launch({ headless: false }); const b = await chromium.launch({ headless: true }) })()'`,
    `node -e 'const { chromium } = require("playwright"); (async () => { const a = await chromium.launch({ headless: false }); const b = await chromium.launch() })()'`,
    `python3 -c 'import os; os.execl("/usr/bin/gimp", "gimp", "-i")'`,
    `python3 -c 'import os; os.execlp("blender", "blender", "-b", "a.blend")'`,
    `python3 -c 'import os; os.execle("/usr/bin/gimp", "gimp", "-i", {})'`,
    `python3 -c 'import os; os.spawnlp(os.P_WAIT, "gimp", "gimp", "-i")'`,
    "printf 'gimp -i' > /tmp/run.sh; bash /tmp/run.sh",
    "printf 'gimp -i' 1> /tmp/run.sh 2> /tmp/err; bash /tmp/run.sh",
  ]
  const allowed = [
    `python3 -c '${PW}a = p.chromium.launch(headless=False, slow_mo=50)'`,
    `python3 -c '${PW}o = dict(headless=False); a = p.chromium.launch(**o)'`,
    `node -e 'const { chromium } = require("playwright"); (async () => { const a = await chromium.launch({ headless: false, slowMo: 50 }) })()'`,
    `python3 -c 'import os; os.execlp("ls", "ls", "-l")'`,
    "printf 'gimp -i' 2> /tmp/errors; bash /tmp/errors",
    "printf 'gimp -i' 2>> /tmp/errors; sh /tmp/errors",
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("Codex on #76, round 8: a named list given to a launch is judged as the command line it is; printf's %q quotes", () => {
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash" })
  const refused = [
    `python3 -c 'import subprocess; cmd = ["gimp", "-i"]; subprocess.run(cmd)'`,
    `python3 -c 'import subprocess; cmd = ("blender", "-b", "a.blend"); subprocess.Popen(cmd)'`,
    `node -e 'const { spawn } = require("child_process"); const cmd = ["blender", "-b", "a.blend"]; spawn(cmd[0], cmd.slice(1))'`,
    "printf '%s\\n' 'gimp -i' | bash", "printf '%q -i\\n' gimp | bash",
  ]
  const allowed = [
    `python3 -c 'import subprocess; cmd = ["ls", "-l"]; subprocess.run(cmd)'`,
    `python3 -c 'import shutil; tools = ["scrot", "xdotool"]; print([shutil.which(t) for t in tools])'`,
    "printf 'echo %q\\n' 'foo; gimp -i' | bash", "printf 'echo %q\\n' 'x$(gimp -i)' | bash",
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("Codex on #76, round 9: printf's width and precision; a DISPLAY in a dictionary that is an environment; a script given to a shell as its input", () => {
  const bash = (cmd, more = {}) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", ...more })
  const refused = [
    "printf '%.4s -i\\n' gimp-extra | bash", "printf '%5s -i\\n' gimp | bash", "printf '%-6s-i\\n' gimp | bash",
    `python3 -c 'import subprocess; subprocess.run(["xterm"], env={"DISPLAY": ":0"})'`,
    `python3 -c 'import subprocess; e = {"DISPLAY": ":0"}; subprocess.run(["xterm"], env=e)'`,
    `python3 -c 'import subprocess; subprocess.run(["xterm"], env=dict(DISPLAY=":0"))'`,
    `node -e 'const { spawn } = require("child_process"); spawn("xterm", [], { env: { DISPLAY: ":0" } })'`,
    `python3 -c 'import os; os.environ["DISPLAY"] = ":0"'`,
    `python3 -c 'import os, subprocess; os.environ.update({"DISPLAY": ":0"}); subprocess.run(["xterm"])'`,
  ]
  const allowed = [
    "printf '%.2s\\n' gimp | bash", "printf '%d\\n' 7 | bash",
    `python3 -c 'import json, subprocess; subprocess.run(["true"]); print(json.dumps({"DISPLAY": ":0"}))'`,
    `node -e 'const { execSync } = require("child_process"); execSync("true"); console.log(JSON.stringify({DISPLAY: ":0"}))'`,
    `python3 -c 'import subprocess; subprocess.run(["true"]); open("/tmp/x.json", "w").write(str({"DISPLAY": ":0"}))'`,
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
  // a shell reads the file it is given as its input, as it reads one it is named
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-stdin-"))
  writeFileSync(path.join(dir, "run.sh"), "gimp -i\n")
  writeFileSync(path.join(dir, "ok.sh"), "echo hello\n")
  for (const cmd of ["bash < run.sh", "bash <run.sh", "sh 0< run.sh", "bash < ./run.sh"])
    assert.match(bash(cmd, { cwd: dir }) ?? "", /GIMP|gimp/, cmd)
  for (const cmd of ["bash < ok.sh", "bash ok.sh 3< run.sh", "cat < run.sh", "wc -l < run.sh"])
    assert.equal(bash(cmd, { cwd: dir }), null, cmd)
})

test("Codex on #76, round 10: the last input wins; the exec family that takes a list; a raw string's backslashes", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-inputs-"))
  writeFileSync(path.join(dir, "safe.sh"), "echo safe\n")
  writeFileSync(path.join(dir, "hidden.sh"), "gimp -i\n")
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", cwd: dir })
  const refused = [
    "bash < safe.sh < hidden.sh", "bash < safe.sh <<< 'gimp -i'", "bash <<'EOF'\necho hi\nEOF\nbash < hidden.sh",
    `python3 -c 'import os; os.spawnv(os.P_WAIT, "/usr/bin/gimp", ["gimp", "-i"])'`,
    `python3 -c 'import os; os.spawnvp(os.P_NOWAIT, "blender", ["blender", "-b", "a.blend"])'`,
    `python3 -c 'import os; os.execv("/usr/bin/gimp", ["gimp", "-i"])'`,
    `python3 -c 'import os; os.execvp("blender", ["blender", "-b", "a.blend"])'`,
    `python3 -c 'import os; os.posix_spawn("/usr/bin/gimp", ["gimp", "-i"], os.environ)'`,
    `python3 -c 'import os; os.system("echo safe\\ngimp -i")'`,
  ]
  const allowed = [
    "bash < hidden.sh < safe.sh", "bash <<< 'gimp -i' < safe.sh",
    `python3 -c 'import os; os.execvp("ls", ["ls", "-l"])'`,
    `python3 -c 'import os; os.system(r"echo safe\\ngimp -i")'`,
    `python3 -c 'import os; os.system(r"echo a\\tb")'`,
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("Codex on #76, round 11: watch -x passes words, not a line; the last redirection holds the output; a wrapper that takes DISPLAY away", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-round11-"))
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", cwd: dir })
  const refused = [
    // the words themselves still start it, and the shell mode is unchanged
    "watch -x -n 1 gimp -i", "watch --exec blender -b a.blend", "watch -n 1 'echo hi; gimp -i'",
    // bundled one-letter options, and the interval's own word: the command begins after them
    "watch -xn 1 gimp -i", "watch -n1 -x gimp -i", "watch -bxn 2 blender -b a.blend", "watch --interval 1 -x gimp -i",
    // the file the output does reach
    "printf 'gimp -i' > first.sh > second.sh; bash second.sh",
    "printf 'gimp -i' > first.sh >> second.sh; bash second.sh",
    // DISPLAY left as it is, or set to another screen inside the program
    `env -u DISPLAY python3 -c 'import os; os.environ.setdefault("DISPLAY", ":0"); os.system("gimp")'`,
    `env -i python3 -c 'import os; os.environ["DISPLAY"] = ":0"; os.system("gimp")'`,
    `python3 -c 'import os; os.environ.setdefault("DISPLAY", ":0"); os.system("gimp")'`.replace("python3", "env -u DISPLAY python3"),
  ]
  const allowed = [
    // the string is one argument of echo: the words after ; are its data
    "watch -x -n 1 echo 'hello; gimp -i'", "watch -xn 1 echo 'a && gimp -i'", "watch --exec echo 'gimp -i'",
    // first.sh is emptied and never written; the text that runs it runs nothing
    "printf 'gimp -i' > first.sh > second.sh; bash first.sh",
    // DISPLAY is taken away and the program sets none: no screen to open on
    `env -u DISPLAY python3 -c 'import os; os.system("gimp")'`,
    // setdefault leaves the agent screen as it is
    `python3 -c 'import os; os.environ.setdefault("DISPLAY", ":0"); os.system("gimp")'`,
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("Codex on #76, round 12: asyncio's exec keeps the words after the program", () => {
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash" })
  const refused = [
    `python3 -c 'import asyncio; asyncio.run(asyncio.create_subprocess_exec("gimp", "-i"))'`,
    `python3 -c 'import asyncio; asyncio.run(asyncio.create_subprocess_exec("blender", "-b", "a.blend"))'`,
    `python3 -c 'import asyncio; asyncio.run(asyncio.create_subprocess_exec("gimp", "-i", stdout=asyncio.subprocess.PIPE))'`,
    `python3 -c 'from asyncio import create_subprocess_exec as go; asyncio.run(go("gimp", "-i"))'`,
  ]
  const allowed = [
    `python3 -c 'import asyncio; asyncio.run(asyncio.create_subprocess_exec("ls", "-l"))'`,
    `python3 -c 'import asyncio; asyncio.run(asyncio.create_subprocess_exec("gimp", "a.xcf"))'`,
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("Codex on #76, round 13: a child's own folder, and a % an escape made", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-cwd-"))
  mkdirSync(path.join(dir, "child"))
  writeFileSync(path.join(dir, "run.sh"), "echo safe\n")
  writeFileSync(path.join(dir, "child", "run.sh"), "gimp -i\n")
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", cwd: dir })
  const refused = [
    `python3 -c 'import subprocess; subprocess.run(["bash", "run.sh"], cwd="child", check=True)'`,
    `python3 -c 'import subprocess; subprocess.run(["bash", "run.sh"], cwd=${JSON.stringify(path.join(dir, "child"))})'`,
    "node -e 'require(\"child_process\").execFileSync(\"bash\", [\"run.sh\"], { cwd: \"child\" })'",
    // the format's own % is still a directive
    "printf 'echo %s\\n' 'x; gimp -i' | bash",
  ]
  const allowed = [
    `python3 -c 'import subprocess; subprocess.run(["bash", "run.sh"], check=True)'`,
    // a % an escape produced is a character printf copies, not a directive it fills in
    "printf 'echo \\x25s\\n' 'foo; gimp -i' | bash",
    "printf 'echo \\45s\\n' 'foo; gimp -i' | bash",
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("Codex on #76, round 14: the folder a shell is in, an executable= override, a here-string on another descriptor", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-r14-"))
  mkdirSync(path.join(dir, "child"))
  writeFileSync(path.join(dir, "run.sh"), "echo safe\n")
  writeFileSync(path.join(dir, "child", "run.sh"), "gimp -i\n")
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", cwd: dir })
  const refused = [
    // the shell moved first: the script the inline program names is the one where it stands
    `cd child && python3 -c 'import subprocess; subprocess.run(["bash", "run.sh"])'`,
    // the list is the argv; executable is the program that is really started
    `python3 -c 'import subprocess; subprocess.run(["echo", "-i"], executable="/usr/bin/gimp")'`,
    `python3 -c 'import subprocess; subprocess.Popen(["echo", "-i"], executable="gimp")'`,
    // the here-string goes to descriptor 3; what the command reads is still the pipe
    "printf 'gimp -i' | bash 3<<< 'echo safe'",
  ]
  const allowed = [
    `python3 -c 'import subprocess; subprocess.run(["bash", "run.sh"])'`,
    `python3 -c 'import subprocess; subprocess.run(["gimp", "-i"], executable="/usr/bin/echo")'`,
    // a here-string that IS the input still counts
    "printf 'echo hi' | bash <<< 'echo safe'",
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("Codex on #76, round 15: where a command stood, and a child's own environment", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-r15-"))
  mkdirSync(path.join(dir, "child"))
  writeFileSync(path.join(dir, "run.sh"), "gimp -i\n")
  writeFileSync(path.join(dir, "child", "run.sh"), "echo safe\n")
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", cwd: dir })
  const refused = [
    // the cd comes after: the inline program ran where it stood, beside the gimp script
    `python3 -c 'import subprocess; subprocess.run(["bash", "run.sh"])' && cd child`,
    // the child is given an environment of its own: ${DISPLAY-:0} is :0 there
    `python3 -c 'import subprocess; subprocess.run(["bash", "-c", "DISPLAY=\${DISPLAY-:0} gimp"], env={})'`,
  ]
  const allowed = [
    // with the shell's own DISPLAY (the agent screen) the same words open on the agent screen
    `python3 -c 'import subprocess; subprocess.run(["bash", "-c", "DISPLAY=\${DISPLAY-:0} gimp"])'`,
    `cd child && python3 -c 'import subprocess; subprocess.run(["bash", "run.sh"])'`,
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("Codex on #76, round 16: a list made in a variable, and an environment that names a display", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-r16-"))
  mkdirSync(path.join(dir, "child"))
  writeFileSync(path.join(dir, "run.sh"), "echo safe\n")
  writeFileSync(path.join(dir, "child", "run.sh"), "gimp -i\n")
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", cwd: dir })
  const refused = [
    // the list is made first and the launch says where it runs
    `python3 -c 'import subprocess; cmd = ["bash", "run.sh"]; subprocess.run(cmd, cwd="child", check=True)'`,
    // an environment of its own that says nothing about the display
    `python3 -c 'import subprocess; subprocess.run(["bash", "-c", "DISPLAY=\${DISPLAY-:0} gimp"], env={})'`,
    // …or one that names another screen
    `python3 -c 'import subprocess; subprocess.run(["bash", "-c", "gimp"], env={"DISPLAY": ":0"})'`,
  ]
  const allowed = [
    `python3 -c 'import subprocess; cmd = ["bash", "run.sh"]; subprocess.run(cmd, check=True)'`,
    // the environment it is given keeps the agent screen: those words open there
    `python3 -c 'import subprocess; subprocess.run(["bash", "-c", "DISPLAY=\${DISPLAY-:0} gimp"], env={"DISPLAY": ":418"})'`,
  ]
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("Codex on #76, round 17: a shell's own characters, one list used twice, and a helper nobody calls", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "in-sight-r17-"))
  mkdirSync(path.join(dir, "hidden")); mkdirSync(path.join(dir, "safe"))
  writeFileSync(path.join(dir, "hidden", "run.sh"), "gimp -i\n")
  writeFileSync(path.join(dir, "safe", "run.sh"), "echo safe\n")
  const bash = (cmd) => outOfSight(cmd, AGENT_DISPLAY, { shell: "/bin/bash", cwd: dir })
  const refused = [
    // shell: true — the characters in the words are the shell's own
    `node -e 'require("child_process").spawnSync("echo", ["safe; gimp -i"], {shell: true})'`,
    `python3 -c 'import subprocess; subprocess.run("echo safe; gimp -i", shell=True)'`,
    // the same list launched twice, the first one in another folder
    `python3 -c 'import subprocess; cmd = ["bash", "run.sh"]; subprocess.run(cmd, cwd="hidden"); subprocess.run(cmd, cwd="safe")'`,
    // a helper that IS called is read as what it does
    `node -e 'function go() { require("child_process").execSync("gimp -i") }; go()'`,
  ]
  const allowed = [
    // without shell mode the words are the command's own data
    `node -e 'require("child_process").spawnSync("echo", ["safe; gimp -i"])'`,
    // defined and never mentioned again: nothing in it runs
    `node -e 'function launchLater() { require("child_process").execSync("gimp -i") }; console.log("helper defined")'`,
  ]
  // own review: a function whose name is written once can still be run on the spot
  for (const cmd of [
    `node -e '(function go() { require("child_process").execSync("gimp -i") })()'`,
    `node -e 'const f = function go() { require("child_process").execSync("gimp -i") }; f()'`,
  ]) refused.push(cmd)
  for (const cmd of refused) assert.match(bash(cmd) ?? "", /^Out of sight: /, cmd)
  for (const cmd of allowed) assert.equal(bash(cmd), null, cmd)
})

test("a refusal holds when the command is put together in pieces (every refused command of this file, replayed)", () => {
  // The forms round 5 found a way through and their kin: a script written in two pieces and run, two files put together
  // by cat, a name in two variables or added to one, in two quoted pieces, with a backslash in it.
  const plain = (cmd) => !/["'`$\\\n;&|()<>{}%~*?[\]#!]/.test(cmd) && cmd.split(" ")[0].length >= 2 && !cmd.split(" ")[0].includes("=")
  const cut = (cmd) => { const [program, ...rest] = cmd.split(" "); const at = Math.ceil(program.length / 2); return [program.slice(0, at), program.slice(at), rest.join(" ")] }
  const forms = [
    (a, b, rest) => `printf '${a}' > /tmp/pieces.sh; printf '${b} ${rest}\\n' >> /tmp/pieces.sh; bash /tmp/pieces.sh`,
    (a, b, rest) => `echo -n '${a}' > pieces.sh; echo '${b} ${rest}' >> pieces.sh; sh pieces.sh`,
    (a, b, rest) => `printf '${a}' > one.txt; printf '${b} ${rest}\\n' > two.txt; cat one.txt two.txt | sh`,
    (a, b, rest) => `printf '%s%s ${rest}\\n' '${a}' '${b}' | sh`,
    (a, b, rest) => `a=${a}; b=${b}; $a$b ${rest}`,
    (a, b, rest) => `a=${a}; a+=${b}; $a ${rest}`,
    (a, b, rest) => `"${a}""${b}" ${rest}`,
    (a, b, rest) => `${a}\\${b} ${rest}`,
  ]
  let judged = 0
  const through = []
  for (const cmd of [...everRefused].filter(plain)) {
    for (const form of forms) {
      const made = form(...cut(cmd))
      judged++
      if (!outOfSight(made, AGENT_DISPLAY, { shell: "/bin/bash" })) through.push(made)
    }
  }
  assert.ok(judged > 1000, `only ${judged} forms judged`)
  assert.deepEqual(through, [])
})

test("a refusal holds in whatever form a variable gives the command (every refused command of this file, replayed)", () => {
  // The forms the round-2 review found a way through: the whole command in a variable (also behind a wrapper of its own,
  // exported, under timeout, through eval and sh -c), and its program in a variable. 0.9.15 refused each of these for the
  // programs it knew (2161 of them from its own tests, compared one by one while this was written: none is let through).
  const plain = (cmd) => !/["'`$\\\n;&|()<>{}]/.test(cmd)
  const forms = [
    (c) => `C="${c}"; $C`, (c) => `C='${c}'; $C`, (c) => `C="${c}"; \${C}`, (c) => `export C="${c}"; $C`, (c) => `C="${c}"; timeout 5 $C`,
    (c) => `C="${c}"; eval $C`, (c) => `C="${c}"; sh -c "$C"`, (c) => `C="env ${c}"; $C`, (c) => `C="nice -n 5 ${c}"; $C`,
    (c) => { const [program, ...rest] = c.split(" "); return program.includes("=") ? null : `P=${program}; $P ${rest.join(" ")}` },
    (c) => { const [program, ...rest] = c.split(" "); return program.includes("=") ? null : `P=${program}; grep -E x notes.txt; $P ${rest.join(" ")}` },
  ]
  let judged = 0
  const through = []
  for (const cmd of [...everRefused].filter(plain)) {
    for (const form of forms) {
      const made = form(cmd)
      if (made === null) continue
      judged++
      if (!outOfSight(made)) through.push(made)
    }
  }
  assert.ok(judged > 1500, `only ${judged} forms judged`)
  assert.deepEqual(through, [])
})

test("which conversations run is told at every change, and an end that was missed is known from the host's own wait", async () => {
  const said = [], feed = [], waits = new Map()
  let wake
  const push = (type, sessionID) => { feed.push({ type, data: { sessionID } }); wake?.() }
  const ctx = {
    session: { wait: ({ sessionID }) => new Promise((resolve) => waits.set(sessionID, resolve)) },
    event: { async *subscribe({ signal }) {
      while (!signal.aborted) {
        while (feed.length) yield feed.shift()
        await new Promise((resolve) => { wake = resolve; signal.addEventListener("abort", resolve, { once: true }) })
      }
    } },
  }
  const settle = () => new Promise((resolve) => setTimeout(resolve, 15))
  const turns = followTurns(ctx, { ask: async (request) => { said.push(request.running); return { ok: true } }, everyMs: 40 })
  await settle()
  assert.deepEqual(said.at(-1), [])
  push("session.execution.started", "ses_one00000")
  await settle()
  turns.ran("ses_two00000")          // a tool call of one whose start nobody saw
  await settle()
  assert.deepEqual(said.at(-1), ["ses_one00000", "ses_two00000"])
  const old = waits.get("ses_one00000")
  push("session.execution.succeeded", "ses_one00000")
  await settle()
  push("session.execution.started", "ses_one00000")
  await settle()
  old()                              // the wait of its turn before says nothing about this one
  await settle()
  assert.deepEqual(turns.running(), ["ses_two00000", "ses_one00000"])
  waits.get("ses_two00000")()
  await settle()
  assert.deepEqual(said.at(-1), ["ses_one00000"])
  const before = said.length
  await new Promise((resolve) => setTimeout(resolve, 100))
  assert.ok(said.length > before, "said again with nothing new")
  turns.stop()
  const after = said.length
  await new Promise((resolve) => setTimeout(resolve, 100))
  assert.equal(said.length, after)
})
