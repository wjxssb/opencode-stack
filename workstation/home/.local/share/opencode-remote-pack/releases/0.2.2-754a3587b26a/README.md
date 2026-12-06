# opencode-remote-pack

Puts OpenCode's host-side (class B) capabilities on a machine you reach over SSH, so a session whose workspace is that
host (`opencode ssh <name>`) has them there: the Kernel driver, SuperTask, document and visual plugins (and
code-intelligence when it is enabled), with everything their options name under `~/.local/{share,opt,bin}`.
Secrets and runtime state never travel: the host's own are used, and the doctor says which are missing.

```
pack.py build                                   # from the live config; prints the pack id and tarball
pack.py install --target user@host              # copy, verify each file on the host, switch at once, run the doctor
pack.py doctor --target user@host               # ready capabilities, and the reason and fix for each other one
pack.py hosts-entry NAME --target user@host --apply   # hosts.json runtimeConfig of the ready ones (backup kept)
opencode ssh sync NAME                          # the controller applies it on the host (rollback: opencode ssh rollback NAME)
pack.py rollback --target user@host             # the host's previous pack
```

By hand on the other machine: copy `pack-<id>.tar.gz` and `host.py`, then
`python3 host.py install --root ~/.local/share/opencode-remote-pack --tarball pack-<id>.tar.gz` and `host.py doctor`.

What stays on this workstation and still works in a remote session: the session itself, models, Trace, Memory, the
reviewer, and the tools that act on this workstation's screen (web, appsandbox, open-computer-use). What a host view
goes without, with its reason: Blender and Files (workstation-only), unclassified servers.

## Full mode (0.2): the remote runs this machine's whole stack

```
pack.py full-install NAME --target T [--remote-packs DIR] [--apt] [--with PROFILES] [--with-keys]
pack.py profile NAME --target T --apply      # ssh.json pinned to this machine's executable, release, database, plugins, MCP
pack.py check NAME                           # opencode ssh --profile NAME --check + plugin/MCP parity
pack.py connect NAME                         # the TUI on the remote (opencode ssh --profile NAME)
```

The committed opencode-setup snapshot goes over as a git bundle (only what is new when the remote has an older one),
the lossless installer writes everything byte for byte, and the profile forwards every loopback provider port this
machine serves (the local model's gateway, 127.0.0.1:18080) back here. Checked on the rebuild VM (2026-11-14):
identity PASS (same ELF, release, database), a real turn on the remote's own OpenCode with the local model ran its
shell tool there. On a fresh machine (0.2.2, snapshot installer of 2026-11-15) the installer runs the Kernel plain
(no protected state there: SuperTask without canonical mode, said in `check` under remote_adjusted), makes the
:418 display's own X authority (GIMP's sandbox mounts it), keeps the local-model roles (--keep-local-model; the
model and Bonsai's load probe are forwarded back), and the browser pairing works on any GTK default (Chrome 157
checked). Left to you, by design: the GitHub login (`check` prints the `gh auth login` command under
waiting_on_you), keys (--with-keys) and the UTP security lab (installed separately). Plugins load per directory:
check after a session has opened one.
