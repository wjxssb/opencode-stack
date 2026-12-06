#!/usr/bin/python3 -B
"""One-shot existing BrowserSkill authorization for an idle isolated browser.

Never touches the user's browser/profile. Pairing material is held in memory and
sent to the existing extension popup over an inherited debug pipe, not TCP.
The normal adapter starts Chrome later, without any debug endpoint.
"""
import fcntl, json, os, pwd, signal, stat, subprocess, sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as browser


def main():
    with browser.PairingLock(exclusive=True):
        pair_idle_browser()


def pair_idle_browser():
    browser.require_audio_boundary('managed')
    browser.require_isolated_bsk()
    browser.profile_identity('managed')
    if browser.bsk('session','list') or browser.connected():
        raise browser.Refused('PAIRING_BROWSER_BUSY','The isolated daemon has a browser or session; nothing was changed.')
    chrome=Path(browser.CHROME_BIN)
    if not chrome.is_absolute() or not chrome.is_file() or not os.access(chrome,os.X_OK):
        raise browser.Refused('PAIRING_BROWSER_UNAVAILABLE','The configured browser executable is unavailable.')
    nodes=(Path('/usr/bin/node'),Path(pwd.getpwuid(os.getuid()).pw_dir)/'.local/bin/node')
    node=next((p.resolve() for p in nodes if p.is_file() and os.access(p,os.X_OK)
               and p.stat().st_uid in (0,os.getuid()) and not p.stat().st_mode & 0o022),None)
    if node is None:
        raise browser.Refused('PAIRING_RUNTIME_UNAVAILABLE','The existing Node runtime is unavailable.')
    fd=os.open(browser.CHROME_DIR,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise browser.Refused('PAIRING_BROWSER_BUSY','The isolated profile is being launched; nothing was changed.') from None
        browser.require_audio_boundary('managed');browser.require_isolated_bsk();browser.profile_identity('managed')
        if browser.chrome_running() or browser.bsk('session','list') or browser.connected():
            raise browser.Refused('PAIRING_BROWSER_BUSY','The isolated browser or daemon is active; nothing was changed.')
        browser.clear_stale_chrome_lock()
        home=browser.STATE/'home'
        home.mkdir(mode=0o700,exist_ok=True)
        st=home.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=0o700:
            raise browser.Refused('PAIRING_STATE_UNQUALIFIED','The private browser home is not an owned 0700 directory.')
        pair=subprocess.run([browser.BSK,'--json','daemon','pair'],env=browser.bsk_env(),stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=20,check=True).stdout.strip()
        parsed=urlsplit(pair)
        if (parsed.scheme!='ws' or parsed.netloc!=f'127.0.0.1:{browser.AUDIO_BSK_PORT}' or not parsed.fragment
                or any(ord(c)<32 or ord(c)==127 for c in pair)):
            raise browser.Refused('PAIRING_RESPONSE_INVALID','BrowserSkill did not return the expected private pairing URL.')
        env=browser.chrome_env()
        env.update(HOME=str(home),XDG_CONFIG_HOME=str(home/'config'),XDG_DATA_HOME=str(home/'data'),
                   XDG_STATE_HOME=str(home/'state'),XDG_CACHE_HOME=str(home/'cache'),
                   XDG_RUNTIME_DIR=browser.AUDIO_RUNTIME,DBUS_SESSION_BUS_ADDRESS='unix:path='+str(Path(browser.AUDIO_RUNTIME)/'no-user-bus'),
                   NO_AT_BRIDGE='1')
        env.pop('DISPLAY',None);env.pop('WAYLAND_DISPLAY',None)
        helper=Path(__file__).with_name('pair-extension-pipe.mjs')
        proc=subprocess.Popen([str(node),str(helper),str(chrome),str(browser.CHROME_DIR),browser.PROFILE_DIR,
                               browser.EXTENSION_ID,str(browser.AUDIO_BSK_PORT)],env=env,stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,start_new_session=True)
        try:
            out,_=proc.communicate(input=pair,timeout=120)
            pair=''
            if proc.returncode!=0 or json.loads(out)!={'status':'PAIRED_PRIVATE_PIPE','debug_tcp_configured':False}:
                raise browser.Refused('PAIRING_FAILED','The private extension pairing did not complete; inspect the isolated browser setup.')
        finally:
            pair=''
            # This process group was just created for the temporary pairing
            # browser; no existing user browser or session is a member.
            if proc.poll() is None:
                try:os.killpg(proc.pid,signal.SIGTERM)
                except ProcessLookupError:pass  # exited between poll and kill
                try:proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:os.killpg(proc.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    proc.wait(timeout=5)
        browser.require_audio_boundary('managed');browser.require_isolated_bsk();browser.profile_identity('managed')
        print(json.dumps({'status':'PAIRED_PRIVATE_PIPE','debug_tcp_configured':False,'normal_browser_started':False}))
    finally:
        os.close(fd)


if __name__=='__main__':
    try:main()
    except (browser.Refused,ValueError,OSError,subprocess.SubprocessError) as error:
        # Never include child output, environment or pairing material in errors.
        print(json.dumps({'status':'REFUSED','code':getattr(error,'code',type(error).__name__)}),file=sys.stderr)
        raise SystemExit(1)
