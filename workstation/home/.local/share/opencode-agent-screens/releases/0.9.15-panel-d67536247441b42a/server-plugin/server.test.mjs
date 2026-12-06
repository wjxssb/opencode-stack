import assert from "node:assert/strict"
import test from "node:test"
import plugin, { AGENT_DISPLAY, before, commands, gapplicationServices, namesAdb, outOfSight, toDesktop, toolBefore } from "./server.js"
import { mkdtempSync, mkdirSync, writeFileSync } from "node:fs"
import os from "node:os"
import path from "node:path"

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

const toUser = (cmd) => assert.match(toDesktop(cmd) ?? "", /^Out of sight: .*user's own desktop/s, cmd)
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
