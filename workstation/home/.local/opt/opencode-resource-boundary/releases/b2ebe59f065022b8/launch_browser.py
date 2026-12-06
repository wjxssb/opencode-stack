"""Fail closed before a trusted browser MCP starts on private display/audio resources."""
from pathlib import Path
import argparse,hashlib,importlib.util,json,os,re,socket,stat,struct,subprocess,sys
AUDIO=Path('/run/user/1000/opencode-browser-audio')
AUTH=Path('/home/frank/.local/state/opencode-browser-private-display/Xauthority')
DISPLAY=':418'
ADAPTER=Path('/home/frank/.local/share/opencode-browser-agent/releases/0.4.43-process-audio-isolation-82a3867040fa6c8c/server.py')
ADAPTER_SHA256='77da028ffffa3ad1a133c6ef601cc45dcedac2d91f26a7f6d365f84b95a185a3'

def validate_display():
 assert AUTH.is_file() and not AUTH.is_symlink() and AUTH.stat().st_uid==os.getuid() and stat.S_IMODE(AUTH.stat().st_mode)==0o600,'private display authority'
 endpoint=Path('/tmp/.X11-unix/X418');st=endpoint.lstat()
 assert stat.S_ISSOCK(st.st_mode)and st.st_uid==os.getuid(),'private display socket'
 with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)as client:
  client.settimeout(2);client.connect(str(endpoint));pid,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
 expected=int(subprocess.check_output(['systemctl','--user','show','opencode-browser-private-display.service','-p','MainPID','--value'],text=True))
 assert pid==expected and uid==os.getuid(),'private display service owner'
 args=Path('/proc',str(pid),'cmdline').read_bytes().split(b'\0')
 assert Path('/proc',str(pid),'exe').resolve()==Path('/usr/bin/Xvfb').resolve(),'private display executable'
 assert os.fsencode(DISPLAY)in args and b'-auth'in args and args[args.index(b'-auth')+1]==os.fsencode(AUTH),'private display binding'
 assert b'-nolisten'in args and args[args.index(b'-nolisten')+1]==b'tcp','private display network'
 return pid

def private_env():
 # Do not inherit a user's desktop session activation token or accessibility bus.
 # Reuse the private sandbox's credential-name and authenticated-URL rules.
 # Native/provider credentials are not browser or visual-decoder inputs.
 credential=re.compile(r'(?:^|_)(?:PASSWORD|PASSWD|SECRET|TOKEN|APIKEY|API_KEY|ACCESS_KEY|AUTH|AUTHORIZATION|CREDENTIALS?)(?:_|$)',re.I)
 authenticated_url=re.compile(r'[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@',re.I)
 env={k:v for k,v in os.environ.items()if not credential.search(k)and not k.upper().endswith('_KEY')and not authenticated_url.search(v)}
 for key in ['WAYLAND_DISPLAY','DESKTOP_STARTUP_ID','XDG_ACTIVATION_TOKEN','AT_SPI_BUS_ADDRESS','GNOME_SETUP_DISPLAY',
             'SSH_AUTH_SOCK','SSH_AGENT_PID','GPG_AGENT_INFO','GNOME_KEYRING_CONTROL','LD_PRELOAD','LD_AUDIT','GTK_MODULES','GTK3_MODULES']:
  env.pop(key,None)
 env.update(DISPLAY=DISPLAY,XAUTHORITY=str(AUTH),XDG_RUNTIME_DIR=str(AUDIO),NO_AT_BRIDGE='1',DBUS_SESSION_BUS_ADDRESS='unix:path='+str(AUTH.parent/'disabled-session-bus'),PULSE_SERVER='unix:'+str(AUDIO/'pulse/native'),
  PIPEWIRE_RUNTIME_DIR=str(AUDIO),PIPEWIRE_REMOTE='pipewire-0',PULSE_CLIENTCONFIG=str(AUDIO/'pulse-client.conf'),
  ALSA_CONFIG_PATH=str(AUDIO/'alsa-null.conf'),SPEECHD_ADDRESS='unix_socket:'+str(AUDIO/'speech-dispatcher-disabled/socket'),SPEECHD_CMD='/usr/bin/false')
 return env

def main():
 p=argparse.ArgumentParser();mode=p.add_mutually_exclusive_group(required=True);mode.add_argument('--launch-config',type=Path);mode.add_argument('--visual-cli',type=Path);p.add_argument('--sha256',required=True);p.add_argument('command',nargs=argparse.REMAINDER);a=p.parse_args()
 command=a.command[1:]if a.command[:1]==['--']else a.command
 pinned=a.launch_config or a.visual_cli
 assert pinned.is_file()and not pinned.is_symlink(),'browser launch input'
 assert hashlib.sha256(pinned.read_bytes()).hexdigest()==a.sha256,'browser launch input drift'
 if a.visual_cli:
  assert len(command)==4 and Path(command[0]).resolve()==Path('/home/frank/.local/bin/node').resolve()and command[1]==str(a.visual_cli)and command[2]=='--request','visual CLI identity'
  assert len(command[3])<=24000,'visual request bound'
  request=json.loads(command[3]);assert request.get('features',{}).get('desktop')is False,'physical desktop must use the passive MCP surface'
 else:
  cfg=json.loads(a.launch_config.read_text());args=cfg['browser']['launchOptions']['args']
  assert '--mute-audio'in args and '--disable-speech-synthesis-api'in args,'browser audio flags'
  assert not any(x.startswith(('--user-data-dir=','--remote-debugging-address='))for x in args),'browser identity override'
  profile=cfg['browser'].get('userDataDir') or cfg['browser']['launchOptions'].get('userDataDir')
  if profile:
   expected=Path('/home/frank/.local/state/opencode-browser-private-display/visible-profile')
   assert Path(profile)==expected and expected.resolve()==expected and not expected.is_symlink(),'browser profile identity override'
 validate_display()
 # Reuse the production adapter's full hardware-free graph qualification.
 # Native shell launches do not inherit the browser MCP's environment block.
 # Bind this process to the same fixed graph before importing the qualifier.
 os.environ['BROWSER_AGENT_AUDIO_RUNTIME']=str(AUDIO)
 os.environ['BROWSER_AGENT_CHROME_DIR']='/home/frank/.local/state/opencode-browser-agent/chrome'
 assert hashlib.sha256(ADAPTER.read_bytes()).hexdigest()==ADAPTER_SHA256,'audio adapter source pin changed'
 sys.path.insert(0,str(ADAPTER.parent));s=importlib.util.spec_from_file_location('qualified_audio_boundary',ADAPTER);m=importlib.util.module_from_spec(s);s.loader.exec_module(m);m.require_audio_boundary('managed')
 assert command,'missing browser MCP command'
 os.execvpe(command[0],command,private_env())
if __name__=='__main__':main()
