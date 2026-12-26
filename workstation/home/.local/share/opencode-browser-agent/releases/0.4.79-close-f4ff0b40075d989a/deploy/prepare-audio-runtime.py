#!/usr/bin/python3 -B
"""Prepare only this agent's private, no-hardware audio runtime files."""
import os,stat
from pathlib import Path
root=Path(os.environ['XDG_RUNTIME_DIR'])
if not root.is_absolute() or root.is_symlink() or root.resolve()!=root:raise SystemExit('private runtime path is not exact')
st=root.stat()
if st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=0o700:raise SystemExit('private runtime ownership or mode is invalid')
state=Path(os.environ['BROWSER_AGENT_STATE'])
if not state.is_absolute() or state.is_symlink() or state.resolve()!=state or state.is_relative_to(root):raise SystemExit('persistent browser state path is invalid')
# A clean installation has no browser state yet. Create only the agent's
# private directory; do not change an existing directory's permissions.
state.mkdir(parents=True,mode=0o700,exist_ok=True)
st=state.stat()
if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=0o700:raise SystemExit('persistent browser state ownership or mode is invalid')
bsk=state/'isolated-bsk'
try:bsk.mkdir(mode=0o700)
except FileExistsError:pass
st=bsk.lstat()
if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=0o700:raise SystemExit('private BSK directory is not owned')
for name,data in {'pulse-client.conf':f'autospawn = no\ndefault-server = unix:{root}/pulse/native\n',
                  'alsa-null.conf':'pcm.!default { type null }\npcm.null { type null }\n'}.items():
 p=root/name
 try:
  fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
 except FileExistsError:
  st=p.lstat()
  if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=0o600 or p.read_text()!=data:raise SystemExit('private runtime file changed: '+name)
 else:
  with os.fdopen(fd,'w') as f:f.write(data);f.flush();os.fsync(f.fileno())
