#!/usr/bin/python3 -B
"""One guarded desktop controller for MCP and CLI; no old OCU dispatcher."""
import argparse,fcntl,json,os,pathlib,signal,subprocess,sys,threading,time
ROOT=pathlib.Path(__file__).resolve().parent
RUNTIME=ROOT if (ROOT/'server.py').is_file() else ROOT.parent.parent/'desktop'
RECORDER=ROOT/'libexec/desktop-recorder'
RECORD=('start','stop','discard','status','polish','proxy')
COMMANDS=('doctor','windows','list-apps','observe','snapshot','act','input','call','cursor-position','screenshot')
HELP='''OpenCode Desktop — semantic-first X11 / Wayland
  mcp                          Start the unified desktop MCP.
  doctor                       Read exact available capabilities.
  windows [--app A --title T]   List live windows (alias: list-apps).
  observe --app A [--title T]   Read current tree; --screenshot adds pixels.
  act ACTION --app A ...       One guarded operation by current name/role.
  call TOOL --args JSON        Call a published desktop_* tool.
  call --calls JSON            Up to 8 explicit calls in one bounded session.
  screenshot --output FILE     Explicit full X11 display PNG.
  cursor-position              Current pointer and display geometry.
  input ACTION ...             Opt-in guarded foreground input.
  record SUBCOMMAND ...        start/stop/discard/status/polish/proxy.
  help | version

act supports --title, --name, --role, --text, --value, --key, --x, --y,
--to-x, --to-y, --amount, --direction, --mouse-button, --click-count,
--allow-focus and --postcondition JSON. Coordinates are returned-image pixels.
Prefer set_text/insert_text/set_value/activate. Select exactly one window.

All desktop commands use the new controller. Old permanent element indexes are
retired; use current selectors or refs within one call batch. Batch items are
{"tool":"desktop_observe","args":{...}}. Scalar $last.observation.snapshot_id
references prior returned data only; no expressions, shell, inference or retry.
Unknown/partial mutation stops the remaining batch. Refs end with the CLI process.

input requires OPEN_COMPUTER_USE_ALLOW_GLOBAL_POINTER_FALLBACKS=1 and still checks
foreground identity; persistent mouse-down/up is retired in favor of bounded drag.
record uses a rebuilt recorder-only utility with no MCP or input dispatcher.
Existing recordings, event formats and rendering options are preserved.
'''

def resolve_refs(value,last):
    if isinstance(value,dict):return {k:resolve_refs(v,last) for k,v in value.items()}
    if isinstance(value,list):return [resolve_refs(v,last) for v in value]
    if isinstance(value,str) and value.startswith('$last.'):
        path=value[6:].split('.')
        if len(path)>8 or any(not p or not all(c.isalnum() or c=='_' for c in p) for p in path):raise ValueError('Invalid bounded data path')
        result=last
        for p in path:result=result[int(p)] if isinstance(result,list) and p.isdigit() else result[p]
        return result
    return value

def select_window(d,app,title,foreground,cancelled):
    data=d.windows(cancelled=cancelled,app=app,title=title)
    if data.get('truncated'):raise ValueError('Window inventory incomplete; no first-match fallback')
    rows=[w for w in data['windows'] if not w.get('surface')]
    if foreground:rows=[w for w in rows if w.get('platform',w).get('active')]
    if len(rows)!=1:raise ValueError('Specify app/title matching exactly one window')
    return rows[0]['window_id']

def action_parser():
    p=argparse.ArgumentParser(prog='ocu act');p.add_argument('action')
    for n in ('app','title','name','role','text','key','direction','semantic-action'):p.add_argument('--'+n)
    for n in ('value','x','y','to-x','to-y'):p.add_argument('--'+n,type=float)
    p.add_argument('--amount',type=int);p.add_argument('--mouse-button',choices=['left','right','middle']);p.add_argument('--click-count',type=int)
    p.add_argument('--allow-focus',action='store_true');p.add_argument('--postcondition',type=json.loads)
    return p

def run_desktop(command,rest):
    sys.path.insert(0,str(RUNTIME));import jsonschema
    from server import Desktop,SCHEMAS,MUTATING
    stop=threading.Event();start=time.monotonic();cancel=lambda:stop.is_set() or time.monotonic()-start>20
    signal.signal(signal.SIGINT,lambda *_:stop.set());signal.signal(signal.SIGTERM,lambda *_:stop.set())
    d=Desktop();lock=None
    def call(name,args):
        nonlocal lock
        if name not in SCHEMAS:raise ValueError('Use unified desktop_* tool names; old index-based calls are retired')
        jsonschema.validate(args,SCHEMAS[name])
        if name in MUTATING and lock is None:
            path=pathlib.Path(os.environ.get('XDG_RUNTIME_DIR',f'/run/user/{os.getuid()}'))/'opencode-desktop-input.lock'
            lock=path.open('a');os.chmod(path,0o600);fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if cancel():raise ValueError('Cancelled or CLI deadline reached')
        data,images=d.call(name,args,cancel)
        return dict(data,images=images) if images else data
    try:
        if command=='doctor':
            if rest:raise ValueError('doctor takes no options')
            return call('desktop_doctor',{})
        if command in ('windows','list-apps','observe','snapshot'):
            p=argparse.ArgumentParser(prog='ocu '+command);p.add_argument('--app');p.add_argument('--title');p.add_argument('--screenshot',action='store_true');a=p.parse_args(rest)
            if command in ('windows','list-apps'):return call('desktop_windows',{k:v for k,v in vars(a).items() if k in ('app','title') and v is not None})
            if not (a.app or a.title):raise ValueError('observe needs --app or --title')
            return call('desktop_observe',{'window_id':select_window(d,a.app,a.title,False,cancel),'screenshot':a.screenshot})
        if command in ('act','input'):
            if command=='input' and os.environ.get('OPEN_COMPUTER_USE_ALLOW_GLOBAL_POINTER_FALLBACKS')!='1':raise ValueError('Manual input requires OPEN_COMPUTER_USE_ALLOW_GLOBAL_POINTER_FALLBACKS=1')
            a=action_parser().parse_args(rest);args={k:v for k,v in vars(a).items() if k not in ('app','title') and v is not None}
            args['action']={'type':'type_keys'}.get(a.action,a.action)
            if args['action'] in ('mouse_down','mousedown','mouse_up','mouseup','move','wait'):raise ValueError('Use bounded click/drag/scroll or symbolic sequence; persistent/global input is retired')
            if command=='act' and not (a.app or a.title):raise ValueError('act needs --app or --title')
            wid=select_window(d,a.app,a.title,command=='input',cancel)
            obs=call('desktop_observe',{'window_id':wid,'screenshot':args['action'] in ('click','drag','scroll')});args['snapshot_id']=obs['snapshot_id']
            if args['action']=='type_keys' and not (a.name or a.role):
                targets=[n for n in obs['tree'] if n.get('editable') and 'focused' in n.get('states',[])]
                if len(targets)!=1:raise ValueError('Exactly one focused editable field is required')
                args['ref']=targets[0]['ref']
            return call('desktop_action',args)
        if command=='call':
            p=argparse.ArgumentParser(prog='ocu call');p.add_argument('tool',nargs='?');p.add_argument('--args',type=json.loads,default={});p.add_argument('--args-file',type=pathlib.Path);p.add_argument('--calls',type=json.loads);p.add_argument('--calls-file',type=pathlib.Path);a=p.parse_args(rest)
            if a.args_file:a.args=json.loads(a.args_file.read_text())
            if a.calls_file:a.calls=json.loads(a.calls_file.read_text())
            if a.calls is None:
                if not a.tool:raise ValueError('call requires a published tool name')
                return call(a.tool,a.args)
            if a.tool or not isinstance(a.calls,list) or not 1<=len(a.calls)<=8:raise ValueError('Use 1–8 calls without positional tool')
            results=[];last=None
            for item in a.calls:
                if not isinstance(item,dict) or set(item)-{'tool','name','args','arguments'}:raise ValueError('Invalid call item')
                name=item.get('tool',item.get('name'));last=call(name,resolve_refs(item.get('args',item.get('arguments',{})),last));results.append(last)
                if name in MUTATING and name!='desktop_session' and last.get('status',last.get('action_result',{}).get('status'))!='verified':return {'status':'partial','results':results,'remaining':len(a.calls)-len(results),'replay':False}
            return {'status':'completed','results':results}
        if command=='cursor-position':
            if rest or not d.x:raise ValueError('Pointer backend unavailable or unexpected options')
            state=d.x.interaction_state()
            if state.get('pointer') is None:raise ValueError('Compositor does not expose pointer coordinates')
            return {'pointer':state['pointer'],'display':d.x.display_fingerprint()}
        raise ValueError('Unknown command; use ocu help')
    finally:
        if lock:lock.close()
        if d.x:d.x.close()

def full_screenshot(rest):
    p=argparse.ArgumentParser(prog='ocu screenshot');p.add_argument('--output','-o',required=True,type=pathlib.Path);p.add_argument('--display');a=p.parse_args(rest)
    if os.environ.get('XDG_SESSION_TYPE')=='wayland':raise ValueError('Use consented desktop_session and desktop_observe for Wayland capture')
    if a.display:os.environ['DISPLAY']=a.display
    sys.path.insert(0,str(RUNTIME));from x11 import X11
    from Xlib import X
    from PIL import Image
    x=X11()
    try:
        g=x.root.get_geometry();raw=x.root.get_image(0,0,g.width,g.height,X.ZPixmap,0xffffffff)
        im=Image.frombytes('RGB',(g.width,g.height),raw.data,'raw','BGRX');im.save(a.output,format='PNG')
        return {'path':str(a.output.resolve()),'width':im.width,'height':im.height,'scope':'explicit full X11 display'}
    finally:x.d.close()

def main(argv=None):
    argv=list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ('help','--help','-h'):
        if len(argv)>2 or (len(argv)==2 and argv[1] not in (*COMMANDS,'mcp','record','version')):raise ValueError('Unknown help topic')
        if len(argv)>1 and argv[1]=='record':os.execv(str(RECORDER),[str(RECORDER),'help'])
        print(HELP);return 0
    command,rest=argv[0],argv[1:]
    if command=='mcp':
        if rest:raise ValueError('mcp takes no extra arguments')
        os.execv('/usr/bin/python3',['/usr/bin/python3','-B',str(RUNTIME/'server.py')])
    if command=='record':
        if not rest or rest[0] not in RECORD:raise ValueError('record requires '+', '.join(RECORD))
        if rest[0] in ('start','stop','discard'):
            sys.path.insert(0,str(RUNTIME));import recording
            def flag(name,default):
                if rest.count(name)>1:raise ValueError('Duplicate '+name)
                if name not in rest:return default
                i=rest.index(name)
                if i+1>=len(rest):raise ValueError(name+' requires a value')
                return rest[i+1]
            pidfile=flag('--pidfile','/tmp/open-computer-use-record.pid')
            if rest[0]=='start':
                started=time.time_ns()
                result=subprocess.run([str(RECORDER),'record',*rest],timeout=15,umask=0o077)
                if result.returncode:return result.returncode
                try:
                    receipt=recording.register_started(pidfile,not_before_ns=started,display=flag('--display',os.environ.get('DISPLAY',':0')).strip())
                except Exception as error:
                    receipt={'status':'annotation_unavailable','recording_may_be_active':True,'reason':str(error),'retry':'Use record status; do not restart blindly.'}
                print(json.dumps({'recording_annotations':receipt}),file=sys.stderr);return 0
            recording.unregister(pidfile)
        os.execv(str(RECORDER),[str(RECORDER),'record',*rest])
    if command=='version':
        if rest:raise ValueError('version takes no arguments')
        print(json.dumps({'name':'OpenCode Desktop','version':'0.3.0','controller':'unified-python','legacy_controller':False}));return 0
    if command not in COMMANDS:raise ValueError('Unknown command; use ocu help')
    if command=='input' and os.environ.get('OPEN_COMPUTER_USE_ALLOW_GLOBAL_POINTER_FALLBACKS')!='1':raise ValueError('Manual input requires OPEN_COMPUTER_USE_ALLOW_GLOBAL_POINTER_FALLBACKS=1')
    result=full_screenshot(rest) if command=='screenshot' else run_desktop(command,rest)
    print(json.dumps(result,ensure_ascii=False));return 0

if __name__=='__main__':
    try:raise SystemExit(main())
    except Exception as error:
        print(json.dumps({'code':getattr(error,'code',type(error).__name__),'error':str(error),'status':'unknown','retry':'Observe before retrying; partial input is never replayed.'}),file=sys.stderr);raise SystemExit(2)
