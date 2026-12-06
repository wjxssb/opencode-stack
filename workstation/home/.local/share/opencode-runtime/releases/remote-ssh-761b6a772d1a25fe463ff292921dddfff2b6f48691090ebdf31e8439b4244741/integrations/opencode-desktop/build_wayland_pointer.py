#!/usr/bin/python3
"""Explicit build step, never called by runtime; no root or shell execution."""
import hashlib,json,pathlib,subprocess
root=pathlib.Path(__file__).resolve().parent
xml=root/'protocols/wlr-virtual-pointer-unstable-v1.xml'
subprocess.run(['wayland-scanner','client-header',str(xml),str(root/'protocols/wlr-virtual-pointer-client.h')],check=True)
subprocess.run(['wayland-scanner','private-code',str(xml),str(root/'protocols/wlr-virtual-pointer-protocol.c')],check=True)
flags=subprocess.check_output(['pkg-config','--cflags','--libs','wayland-client'],text=True).split()
subprocess.run(['cc','-O2','-Wall','-Wextra','-Werror',str(root/'wayland_pointer.c'),str(root/'protocols/wlr-virtual-pointer-protocol.c'),'-o',str(root/'wayland-pointer'),*flags],check=True)
files=[xml,root/'wayland_pointer.c',root/'protocols/wlr-virtual-pointer-client.h',root/'protocols/wlr-virtual-pointer-protocol.c',root/'wayland-pointer']
print(json.dumps({'files':{str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files},'compiler':subprocess.check_output(['cc','--version'],text=True).splitlines()[0]},indent=2))
