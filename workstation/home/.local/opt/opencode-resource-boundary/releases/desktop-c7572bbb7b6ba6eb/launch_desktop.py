"""Qualify private audio, then launch the private-only sandbox server."""
from pathlib import Path
import hashlib,importlib.util,os,sys
ADAPTER=Path('/home/frank/.local/share/opencode-browser-agent/releases/0.4.43-process-audio-isolation-82a3867040fa6c8c/server.py')
ADAPTER_SHA256='77da028ffffa3ad1a133c6ef601cc45dcedac2d91f26a7f6d365f84b95a185a3'
def main():
 assert os.environ.get('OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY')=='1','private-only desktop required'
 assert os.environ.get('OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME')=='/run/user/1000/opencode-browser-audio','private audio binding'
 assert hashlib.sha256(ADAPTER.read_bytes()).hexdigest()==ADAPTER_SHA256,'audio adapter source pin changed'
 sys.path.insert(0,str(ADAPTER.parent));s=importlib.util.spec_from_file_location('qualified_audio_boundary',ADAPTER);m=importlib.util.module_from_spec(s);s.loader.exec_module(m);m.require_audio_boundary('managed')
 command=sys.argv[1:];assert command,'missing sandbox command';os.execvpe(command[0],command,dict(os.environ))
if __name__=='__main__':main()
