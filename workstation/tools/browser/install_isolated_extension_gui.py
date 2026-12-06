#!/usr/bin/python3 -B
"""Provide a private X display for install_isolated_extension.mjs (mode gui), so Chrome's Load unpacked flow runs
with nothing on the user's screen. Run as: dbus-run-session -- python3 -B install_isolated_extension_gui.py
<user-data-dir> <extension-dir> <extension-id>"""
import os, select, shutil, signal, subprocess, sys, tempfile, time
from pathlib import Path

root, extension, expected = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
normal = (Path.home() / ".config/google-chrome").resolve()
assert root.resolve() == root and not root.is_relative_to(normal) and (root.stat().st_mode & 0o777) == 0o700
env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "SHOT")}
env.update(GTK_USE_PORTAL="0", NO_AT_BRIDGE="1")
children = []
# The folder chooser is xdg-desktop-portal-gtk's GTK 3 dialog. With GTK's default startup-mode 'recent' it opens on
# Recent, where a typed folder path does not enable Select, so Load unpacked never returns. Give the portal its own
# GSettings (keyfile backend in a private XDG_CONFIG_HOME) so the dialog behaves the same on every host, whatever the
# user's dconf says.
settings = Path(tempfile.mkdtemp(prefix="pair-browser-gsettings-"))
(settings / "glib-2.0/settings").mkdir(parents=True)
(settings / "glib-2.0/settings/keyfile").write_text(
    "[org/gtk/settings/file-chooser]\nstartup-mode='cwd'\nlocation-mode='path-bar'\n")
try:
    rf, wf = os.pipe()
    children.append(subprocess.Popen(["/usr/bin/Xvfb", "-displayfd", str(wf), "-screen", "0", "1280x900x24", "-nolisten", "tcp"],
                                     env=env, pass_fds=(wf,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    os.close(wf)
    assert select.select([rf], [], [], 10)[0], "XVFB_START_FAILED"
    env["DISPLAY"] = ":" + os.read(rf, 32).decode().strip()
    # D-Bus-activated helpers (Chrome's folder chooser goes through the desktop portal) must open on this display too.
    subprocess.run(["/usr/bin/gdbus", "call", "--session", "--dest", "org.freedesktop.DBus", "--object-path", "/org/freedesktop/DBus",
                    "--method", "org.freedesktop.DBus.UpdateActivationEnvironment",
                    "{'DISPLAY': '%s', 'XDG_RUNTIME_DIR': '%s', 'GTK_USE_PORTAL': '0', 'GSETTINGS_BACKEND': 'keyfile', "
                    "'XDG_CONFIG_HOME': '%s'}" % (env["DISPLAY"], env["XDG_RUNTIME_DIR"], settings)],
                   env=env, check=True, timeout=10, stdout=subprocess.DEVNULL)
    children.append(subprocess.Popen(["/usr/bin/openbox"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    time.sleep(1)
    helper = Path(__file__).with_name("install_isolated_extension.mjs")
    sys.exit(subprocess.run(["/home/frank/.local/bin/node", str(helper), "/usr/bin/google-chrome", str(root), "Default",
                             extension, expected, "gui"], env=env, timeout=180).returncode)
finally:
    for p in reversed(children):
        if p.poll() is None: p.send_signal(signal.SIGTERM)
    for p in children:
        try: p.wait(timeout=10)
        except subprocess.TimeoutExpired: p.kill()
    shutil.rmtree(settings, ignore_errors=True)
