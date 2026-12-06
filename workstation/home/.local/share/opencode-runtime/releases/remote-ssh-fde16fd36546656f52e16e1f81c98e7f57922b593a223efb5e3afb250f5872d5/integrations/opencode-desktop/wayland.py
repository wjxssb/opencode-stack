"""Wayland adapters: official consented portals and explicit Sway authority.

AT-SPI belongs to backend.py. Portal stream identity is never guessed from an
application title. Sway input is enabled only on a proven headless seat without
physical devices; this is real isolated Wayland verification, not qualification
of input into the user's GNOME session.
"""
import base64, hashlib, io, json, math, os, pathlib, selectors, shutil, socket, stat, struct, subprocess, time, uuid
from PIL import Image
from platforms import PlatformError

IMAGE_TTL=60

class VirtualPointer:
    def __init__(self,env):
        executable=pathlib.Path(__file__).with_name('wayland-pointer')
        if not executable.is_file():raise PlatformError('INPUT_UNAVAILABLE','Build the reviewed Wayland pointer helper before use.')
        self.p=subprocess.Popen([str(executable)],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:self._reply('ready');time.sleep(.02) # Let clients bind the new wl_pointer capability.
        except BaseException:self.close();raise
    def _reply(self,expected):
        with selectors.DefaultSelector() as selector:
            selector.register(self.p.stdout,selectors.EVENT_READ)
            if not selector.select(1):raise PlatformError('INPUT_TIMEOUT','Virtual pointer response timed out.')
            if self.p.stdout.readline().strip()!=expected:raise PlatformError('INPUT_FAILED','Virtual pointer did not acknowledge the event.')
    def send(self,command):
        self.p.stdin.write(command+'\n');self.p.stdin.flush();self._reply('ok')
    def close(self):
        if self.p.poll() is None:
            try:self.p.stdin.close();self.p.wait(timeout=1)
            except (BrokenPipeError,subprocess.TimeoutExpired):self.p.terminate();self.p.wait(timeout=1)

def check_cancel(cancelled):
    if cancelled():raise PlatformError('CANCELLED','No further input was sent.')

def encoded_capture(image,info,backend,identity):
    image=image.convert('RGB');width,height=image.size;digest=hashlib.sha256(image.tobytes()).hexdigest()
    image.thumbnail((1600,1600));buf=io.BytesIO();image.save(buf,format='PNG')
    data=base64.b64encode(buf.getvalue()).decode('ascii')
    if len(data)>5*1024*1024:raise PlatformError('IMAGE_TOO_LARGE','Encoded image exceeds the transport budget.')
    receipt=dict(backend=backend,focus_changed=False,pointer_moved=False,captured_at=time.time(),
        source_width=width,source_height=height,image_width=image.width,image_height=image.height,
        scale_x=width/image.width,scale_y=height/image.height,sha256=digest,identity=identity,
        identity_fingerprint=hashlib.sha256(identity.encode()).hexdigest(),native_id=info.get('native_id'),
        pixel_bounds=info['pixel_bounds'],origin=info.get('origin','client-window'))
    return receipt,{'type':'image','mimeType':'image/png','data':data}

class Wayland:
    name='wayland-portal'
    def __init__(self,env=None,portal_factory=None,reader_factory=None):
        self.env=dict(os.environ if env is None else env);self.portal_factory=portal_factory;self.reader_factory=reader_factory
        self.portal=None;self.readers={};self.streams={};self.nonce=uuid.uuid4().hex;self.generation=0
    def capabilities(self):
        from portal import probe_readiness
        if not hasattr(self,'_readiness_cache') or time.monotonic()-self._readiness_cache[0]>1:
            self._readiness_cache=(time.monotonic(),probe_readiness(self.env,self.name=='wayland-gnome-portal'))
        readiness=self._readiness_cache[1]
        return {'platform':self.name,'connected':bool(self.portal and not self.portal.closed),
                'capture':'consented_portal_stream','consent_required':True,'window_identity':False,
                'focus_query':False,'physical_input':False,
                'readiness':readiness,'capture_ready':bool(self.portal and not self.portal.closed and readiness['capture_dependencies_ready']),
                'limitation':'Standard portals do not expose app PID/window identity, focus or user takeover. AT-SPI semantics remain available; protected physical input requires compositor authority.'}
    def connect(self,cancelled=lambda:False,devices=0):
        check_cancel(cancelled)
        if self.portal and not self.portal.closed and self.portal.devices==devices:return self.capabilities()
        self.close();self.generation+=1
        from portal import Portal, PipeWireReader
        self.portal=(self.portal_factory or Portal)(self.env.get('DBUS_SESSION_BUS_ADDRESS'))
        try:
            streams=self.portal.connect(cancelled,devices=devices)
            for node,props in streams:
                node=int(node);key=f'wayland:{self.nonce}:{self.generation}:{node}'
                self.streams[key]={'window_id':key,'node_id':node,'native_id':node,'backend':self.name,'pid':None,
                    'title':f'Portal-selected stream {node}','source_type':props.get('source_type'),
                    'portal_properties':props,'identity_scope':'portal-session-stream','active':None,
                    'mapped':True,'origin':'portal-stream','pixel_bounds':None}
                self.readers[key]=(self.reader_factory or PipeWireReader)(self.portal.pipewire_fd(),node)
            check_cancel(cancelled)
            return self.capabilities()
        except BaseException:self.close();raise
    def windows(self):
        if self.portal:
            try:self.portal.ensure()
            except PlatformError:self.close();return []
        return [dict(v) for v in self.streams.values()]
    def window(self,meta):
        if not self.portal:raise PlatformError('CONSENT_REQUIRED','Explicitly connect to the portal before capture.')
        self.portal.ensure();key=meta.get('window_id')
        if key not in self.streams:raise PlatformError('UNBOUND_WINDOW','Portal stream cannot be equated with an AT-SPI window. Select its current explicit stream ID.')
        return self.readers[key],dict(self.streams[key])
    def pixels(self,meta,cancelled=lambda:False):
        check_cancel(cancelled);reader,info=self.window(meta)
        image,frame=reader.capture(cancelled);self.portal.ensure();check_cancel(cancelled)
        info['pixel_bounds']={'x':0,'y':0,'width':image.width,'height':image.height}
        info['frame']=frame;self.streams[info['window_id']].update(pixel_bounds=info['pixel_bounds'])
        return image,info
    def bind(self,meta):
        _,info=self.window(meta)
        return dict(meta,backend=self.name,native_id=info['node_id'],
                    identity_fingerprint=hashlib.sha256(info['window_id'].encode()).hexdigest())
    def capture(self,meta,cancelled=lambda:False):
        image,info=self.pixels(meta,cancelled)
        shot,content=encoded_capture(image,info,self.name,info['window_id'])
        shot.update(frame=info['frame'],portal_properties=info['portal_properties'],target_binding='portal-stream-only',display_fingerprint=self.display_fingerprint())
        shot['captured_at']=info['frame'].get('received_at',shot['captured_at'])
        return shot,content
    def fresh(self,meta,shot,cancelled=lambda:False):
        check_cancel(cancelled)
        if not shot or time.time()-shot['captured_at']>IMAGE_TTL:raise PlatformError('STALE_IMAGE','Capture a new portal frame.')
        image,info=self.pixels(meta,cancelled)
        if shot['identity']!=info['window_id'] or shot['pixel_bounds']!=info['pixel_bounds'] or shot['sha256']!=hashlib.sha256(image.tobytes()).hexdigest():
            raise PlatformError('STALE_IMAGE','Portal session, stream, geometry or pixels changed.')
        return info
    def active(self):return None
    def interaction_state(self):
        return {'available':False,'active':None,'pointer':None,'held_input':None,
                'reason':'Standard portal exposes neither focus nor global input state.'}
    def display_fingerprint(self):
        properties={k:v['portal_properties'] for k,v in self.streams.items()}
        return {'available':bool(self.streams),'scope':'consented-streams-only','layout':properties,
                'sha256':hashlib.sha256(json.dumps(properties,sort_keys=True).encode()).hexdigest()}
    def check(self,meta,cancelled=lambda:False):
        check_cancel(cancelled)
        raise PlatformError('TARGET_GUARD_UNAVAILABLE','The standard Wayland portal cannot verify app focus or prevent input after user takeover. No input sent.')
    def focus(self,meta,cancelled=lambda:False):return self.check(meta,cancelled)
    def text(self,meta,text,cancelled=lambda:False,focus_guard=lambda:None):return self.check(meta,cancelled)
    def key(self,meta,key,cancelled=lambda:False):return self.check(meta,cancelled)
    def pointer(self,meta,shot,kind,x,y,to_x=None,to_y=None,amount=1,direction='down',cancelled=lambda:False,mouse_button='left',click_count=1):return self.check(meta,cancelled)
    def close(self):
        errors=[]
        for reader in self.readers.values():
            try:reader.close()
            except Exception as exc:errors.append(str(exc))
        self.readers={};self.streams={}
        portal=self.portal;self.portal=None
        if portal:
            try:portal.close()
            except Exception as exc:errors.append(str(exc))
        if errors:raise PlatformError('CLEANUP_FAILED','Owned resource cleanup had errors; every reader and portal was attempted.',{'errors':errors})

class Sway:
    """Documented Sway IPC identity/focus plus native wlroots capture/keyboard.

    IPC commands are constructed internally from checked numeric IDs/coordinates
    and fixed enums. No caller-provided command or shell is exposed.
    """
    name='wayland-sway'
    def __init__(self,env=None):
        self.env=dict(os.environ if env is None else env);self.closed=False
        self.path=self.env.get('SWAYSOCK','');self.nonce=uuid.uuid4().hex;self.tokens={};self.peer=None
        if not self.path:raise PlatformError('COMPOSITOR_UNAVAILABLE','SWAYSOCK is required.')
        self.grim=shutil.which('grim',path=self.env.get('PATH'));self.wtype=shutil.which('wtype',path=self.env.get('PATH'))
        self._ipc(7) # GET_VERSION, validates socket ownership and peer on construction.
        self._verify_wayland_peer()
    def _verify_wayland_peer(self):
        name=self.env.get('WAYLAND_DISPLAY','')
        path=name if os.path.isabs(name) else os.path.join(self.env.get('XDG_RUNTIME_DIR',''),name)
        if not name:raise PlatformError('COMPOSITOR_UNAVAILABLE','Wayland socket is unspecified.')
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            sock.settimeout(1);sock.connect(path)
            pid,uid,_=struct.unpack('3i',sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if (pid,uid)!=(self.peer[0],os.getuid()):raise PlatformError('COMPOSITOR_MISMATCH','Wayland and Sway IPC sockets belong to different compositor instances.')
    def _ipc(self,kind,payload=''):
        if getattr(self,'closed',False):raise PlatformError('SESSION_CLOSED','Sway adapter closed; explicitly connect again.')
        st=os.stat(self.path)
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid!=os.getuid():raise PlatformError('COMPOSITOR_UNAVAILABLE','Sway socket must belong to the current user.')
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            deadline=time.monotonic()+2;sock.settimeout(2);sock.connect(self.path)
            pid,uid,gid=struct.unpack('3i',sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if uid!=os.getuid():raise PlatformError('COMPOSITOR_UNAVAILABLE','Sway peer belongs to another user.')
            identity=(pid,st.st_dev,st.st_ino)
            if self.peer is not None and identity!=self.peer:raise PlatformError('SESSION_CLOSED','Compositor instance changed; reconnect required.')
            self.peer=identity;data=payload.encode('utf-8');sock.sendall(b'i3-ipc'+struct.pack('<II',len(data),kind)+data)
            def read(size):
                result=b''
                while len(result)<size:
                    remaining=deadline-time.monotonic()
                    if remaining<=0:raise PlatformError('COMPOSITOR_TIMEOUT','Sway IPC exceeded its total response budget.')
                    sock.settimeout(remaining)
                    try:chunk=sock.recv(size-len(result))
                    except socket.timeout as exc:raise PlatformError('COMPOSITOR_TIMEOUT','Sway IPC exceeded its total response budget.') from exc
                    if not chunk:raise PlatformError('COMPOSITOR_UNAVAILABLE','Sway closed IPC response.')
                    result+=chunk
                return result
            header=read(14);length,response_kind=struct.unpack('<II',header[6:])
            if header[:6]!=b'i3-ipc' or response_kind!=kind or length>8*1024*1024:raise PlatformError('COMPOSITOR_UNAVAILABLE','Invalid Sway IPC response.')
            return json.loads(read(length))
    def _command(self,command):
        result=self._ipc(0,command)
        if not result or not all(v.get('success') for v in result):raise PlatformError('INPUT_FAILED','Compositor rejected operation.',{'response':result})
        return result
    def _isolated(self):
        try:
            pid=self.peer[0];environment=pathlib.Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
            if b'WLR_BACKENDS=headless' not in environment:return False
            outputs=self._ipc(3)
            if len(outputs)!=1 or not outputs[0].get('name','').startswith('HEADLESS-'):return False
            if outputs[0].get('rect',{}).get('x')!=0 or outputs[0].get('rect',{}).get('y')!=0:return False
            inputs=self._ipc(100)
            # Hardware/libinput devices are never allowed for this guarded path.
            return not any('libinput' in v for v in inputs)
        except (OSError,PlatformError):return False
    def capabilities(self):
        if getattr(self,'closed',False):return {'platform':self.name,'connected':False,'window_identity':False,'focus_query':False,'capture':False,'physical_input':False,'consent_required':False}
        return {'platform':self.name,'connected':True,'window_identity':True,'focus_query':True,
                'capture':bool(self.grim),'physical_input':bool(self.wtype and self._isolated()),
                'consent_required':False,'input_scope':'proven headless compositor without physical devices',
                'capture_scope':'foreground visible window via compositor screencopy; no implicit raise'}
    def connect(self,cancelled=lambda:False,**kwargs):
        check_cancel(cancelled)
        if getattr(self,'closed',False):self.__init__(self.env)
        check_cancel(cancelled);return self.capabilities()
    def _walk(self,node):
        yield node
        for child in node.get('nodes',[])+node.get('floating_nodes',[]):yield from self._walk(child)
    def windows(self):
        if getattr(self,'closed',False):return []
        result=[]
        for node in self._walk(self._ipc(4)):
            if not node.get('pid') or node.get('type') not in ('con','floating_con'):continue
            cid=int(node['id']);pid=int(node['pid']);key=f'sway:{self.nonce}:{cid}:{pid}'
            rect=node.get('rect',{});client=node.get('window_rect',{})
            bounds={'x':rect.get('x',0)+client.get('x',0),'y':rect.get('y',0)+client.get('y',0),
                    'width':client.get('width',rect.get('width',0)),'height':client.get('height',rect.get('height',0))}
            info={'window_id':key,'sway_id':cid,'native_id':cid,'backend':self.name,'pid':pid,'title':node.get('name',''),'app_id':node.get('app_id'),
                  'pixel_bounds':bounds,'active':bool(node.get('focused')),'mapped':bool(node.get('visible',True)),
                  'states':[],'origin':'client-window','identity_scope':'compositor-instance-container-pid'}
            self.tokens[key]=(cid,pid);result.append(info)
        return result
    def window(self,meta):
        windows=self.windows()
        if meta.get('window_id','').startswith('sway:'):
            matches=[w for w in windows if w['window_id']==meta['window_id'] and self.tokens.get(w['window_id'])==(w['sway_id'],w['pid'])]
        else:matches=[w for w in windows if w['pid']==meta.get('pid') and w['title']==meta.get('title')]
        if len(matches)!=1:raise PlatformError('AMBIGUOUS_WINDOW','Expected one live Sway window with exact identity.')
        info=matches[0]
        if meta.get('observed_sway_id',info['sway_id'])!=info['sway_id']:raise PlatformError('STALE_WINDOW','Observed Sway container was replaced.')
        return info['sway_id'],info
    def bind(self,meta):
        _,info=self.window(meta)
        return dict(meta,backend=self.name,native_id=info['sway_id'],observed_sway_id=info['sway_id'],
                    identity_fingerprint=hashlib.sha256(info['window_id'].encode()).hexdigest())
    def active(self):
        seats=self._ipc(101)
        if len(seats)!=1:raise PlatformError('UNSUPPORTED_SEAT','Only a unique compositor seat is supported.')
        return int(seats[0].get('focus',0))
    def interaction_state(self):
        if getattr(self,'closed',False):return {'available':False,'active':None,'pointer':None,'held_input':None}
        isolated=self._isolated()
        return {'available':isolated,'active':self.active(),'pointer':None,'pointer_available':False,
                'held_input':False if isolated else None,'scope':'headless-seat-focus'}
    def display_fingerprint(self):
        layout=[{k:output.get(k) for k in ('name','rect','scale','transform','active','current_mode')} for output in self._ipc(3)]
        return {'available':True,'layout':layout,'sha256':hashlib.sha256(json.dumps(layout,sort_keys=True).encode()).hexdigest()}
    def check(self,meta,cancelled=lambda:False):
        check_cancel(cancelled);cid,info=self.window(meta)
        if self.active()!=cid:raise PlatformError('FOCUS_LOST','Target lost compositor focus; no remaining input sent.')
        if not self._isolated():raise PlatformError('TARGET_GUARD_UNAVAILABLE','Physical-device takeover cannot be queried by Sway IPC; input is restricted to proven headless seats.')
        check_cancel(cancelled)
        return cid,info
    def focus(self,meta,cancelled=lambda:False):
        check_cancel(cancelled)
        if not self._isolated():raise PlatformError('TARGET_GUARD_UNAVAILABLE','Focus mutation restricted to the qualified isolated seat.')
        cid,info=self.window(meta);before=self.active();check_cancel(cancelled);self._command(f'[con_id={cid}] focus')
        self.check(meta,cancelled)
        return {'status':'verified','focus_changed':before!=cid,'pointer_moved':False}
    def pixels(self,meta,cancelled=lambda:False):
        check_cancel(cancelled);cid,info=self.window(meta)
        if self.active()!=cid:raise PlatformError('NOT_FOREGROUND','Sway capture cannot prove unobscured background-window pixels; no focus change made.')
        if not self.grim:raise PlatformError('CAPTURE_UNAVAILABLE','grim is not installed.')
        b=info['pixel_bounds'];geometry=f"{b['x']},{b['y']} {b['width']}x{b['height']}"
        result=subprocess.run([self.grim,'-s','1','-g',geometry,'-'],env=self.env,capture_output=True,timeout=3)
        check_cancel(cancelled)
        if result.returncode:raise PlatformError('CAPTURE_FAILED',result.stderr.decode('utf-8','replace')[:500])
        image=Image.open(io.BytesIO(result.stdout)).convert('RGB')
        _,after=self.window(meta)
        if after['pixel_bounds']!=b or self.active()!=cid:raise PlatformError('STALE_IMAGE','Window changed during capture.')
        if image.size!=(b['width'],b['height']):raise PlatformError('PIXEL_FORMAT','Compositor capture geometry differs from the window bounds.')
        return image,info
    def capture(self,meta,cancelled=lambda:False):
        image,info=self.pixels(meta,cancelled)
        shot,content=encoded_capture(image,info,self.name,info['window_id'])
        shot['display_fingerprint']=self.display_fingerprint()
        return shot,content
    def fresh(self,meta,shot,cancelled=lambda:False):
        check_cancel(cancelled)
        if not shot or time.time()-shot['captured_at']>IMAGE_TTL:raise PlatformError('STALE_IMAGE','Capture a current window image.')
        image,info=self.pixels(meta,cancelled)
        if shot.get('identity')!=info['window_id'] or shot['pixel_bounds']!=info['pixel_bounds'] or shot['sha256']!=hashlib.sha256(image.tobytes()).hexdigest():raise PlatformError('STALE_IMAGE','Window identity, geometry or pixels changed.')
        return info
    def _wtype(self,args):
        if not self.wtype:raise PlatformError('INPUT_UNAVAILABLE','wtype is not installed.')
        result=subprocess.run([self.wtype,*args],env=self.env,capture_output=True,timeout=2)
        if result.returncode:raise PlatformError('INPUT_FAILED',result.stderr.decode('utf-8','replace')[:500])
    def text(self,meta,text,cancelled=lambda:False,focus_guard=lambda:None):
        if len(text)>4096 or '\0' in text:raise PlatformError('INVALID_ARGUMENT','Text must contain at most4096 non-NUL characters.')
        sent=0
        try:
            for char in text:
                self.check(meta,cancelled);focus_guard();self.check(meta,cancelled)
                self._wtype(['-s','20','-d','10','-k','Return'] if char=='\n' else ['-s','20','-d','10','--',char]);sent+=1
            return {'status':'performed','characters_dispatched':sent,'verified':False,'focus_changed':False,'pointer_moved':False}
        except PlatformError as exc:
            if not sent:raise
            return {'status':'partial','characters_dispatched':sent,'verified':False,'code':exc.code,'reason':str(exc)}
    def key(self,meta,key,cancelled=lambda:False):
        names=key.split('+');aliases={'ctrl':'ctrl','alt':'alt','shift':'shift','super':'logo'}
        if not 1<=len(names)<=4 or any(n.lower() not in aliases for n in names[:-1]):raise PlatformError('INVALID_KEY','One chord with supported modifiers is required.')
        final={'enter':'Return','return':'Return','esc':'Escape','tab':'Tab','backspace':'BackSpace'}.get(names[-1].lower(),names[-1])
        if not final or len(final)>40 or not all(c.isalnum() or c=='_' for c in final):raise PlatformError('INVALID_KEY','Unsupported keysym name.')
        self.check(meta,cancelled);args=[]
        for mod in names[:-1]:args+=['-M',aliases[mod.lower()]]
        args+=['-k',final]
        for mod in reversed(names[:-1]):args+=['-m',aliases[mod.lower()]]
        self._wtype(['-s','20',*args,'-s','10'])
        return {'status':'performed','verified':False,'focus_changed':False,'pointer_moved':False}
    def pointer(self,meta,shot,kind,x,y,to_x=None,to_y=None,amount=1,direction='down',cancelled=lambda:False,mouse_button='left',click_count=1):
        self.check(meta,cancelled);self.fresh(meta,shot,cancelled)
        if kind not in ('click','drag','scroll') or mouse_button not in ('left','middle','right') or not 1<=click_count<=3 or not 1<=amount<=10:raise PlatformError('INVALID_ARGUMENT','Invalid bounded pointer operation.')
        b=shot['pixel_bounds']
        def point(x,y):
            if not isinstance(x,(int,float)) or not isinstance(y,(int,float)) or not (0<=x<shot['image_width'] and 0<=y<shot['image_height']):raise PlatformError('OUT_OF_BOUNDS','Point lies outside current image.')
            return b['x']+math.floor(x*shot['scale_x']),b['y']+math.floor(y*shot['scale_y'])
        start=point(x,y);end=point(to_x,to_y) if kind=='drag' else start
        button={'left':272,'middle':274,'right':273}[mouse_button]
        if kind=='scroll':
            if direction not in ('up','down','left','right'):raise PlatformError('INVALID_ARGUMENT','Invalid wheel direction.')
        held=False;count=0;device=None
        output=self._ipc(3)[0]['rect']
        def move(p):
            self.check(meta,cancelled)
            device.send(f"motion {p[0]} {p[1]} {output['width']} {output['height']}")
        try:
            device=VirtualPointer(self.env)
            for _ in range(amount if kind=='scroll' else click_count if kind=='click' else 1):
                move(start);self.check(meta,cancelled)
                if kind=='scroll':device.send(f"axis {0 if direction in ('up','down') else 1} {-1 if direction in ('up','left') else 1}")
                else:device.send(f'button {button} 1');held=True
                if kind=='drag':
                    for step in range(1,13):move((round(start[0]+(end[0]-start[0])*step/12),round(start[1]+(end[1]-start[1])*step/12)));time.sleep(.015)
                if held:device.send(f'button {button} 0');held=False
                count+=1
            return {'status':'performed','verified':False,'actions_sent':count,'focus_changed':False,'pointer_moved':True}
        except PlatformError as exc:
            exc.details={'status':'partial' if count or held else 'failed','actions_sent':count};raise
        finally:
            try:
                if held and device:device.send(f'button {button} 0')
            finally:
                if device:device.close()
    def close(self):self.tokens.clear();self.closed=True

class GnomeWayland(Wayland):
    """Portal input plus separately authenticated, read-only GNOME authority.

    Fully implemented dispatch remains capability-gated until the companion is
    enabled at session startup and the portal grants the requested devices.
    No extension installation or desktop consent occurs in this constructor.
    """
    name='wayland-gnome-portal'
    def __init__(self,env=None,portal_factory=None,reader_factory=None,authority_factory=None):
        super().__init__(env,portal_factory,reader_factory)
        self.authority=None;self.authority_factory=authority_factory;self.authority_error=None
    def connect(self,cancelled=lambda:False,devices=0):
        try:
            super().connect(cancelled,devices)
            from portal import GnomeAuthority
            try:self.authority=(self.authority_factory or GnomeAuthority)(self.portal);self.authority_error=None
            except PlatformError as exc:self.authority=None;self.authority_error={'code':exc.code,'message':str(exc)}
            result=self.capabilities();check_cancel(cancelled);return result
        except BaseException:
            try:self.close()
            except Exception:pass
            raise
    def capabilities(self):
        result=super().capabilities()
        result.update(platform=self.name,authority_available=bool(self.authority),authority_error=self.authority_error,
                      gnome_extension_required=True)
        if self.authority:
            try:
                state=self.authority.interaction_state();known=bool(state.get('held_input_known'))
                result.update(window_identity=True,focus_query=True,physical_input=bool(known and self.portal and self.portal.devices),
                    held_input_known=known,input_state_reason=state.get('input_state_reason'),
                    setup='Optional GNOME46 companion must be installed/enabled by the user; portal consent and existing read-only EVIOCGKEY access to every compositor physical input device are required. No automatic permissions or service changes.',
                    limitation='Portal input requires a mapped monitor stream, exact focused window and unchanged physical-input epoch; no automatic focus or raise.')
            except PlatformError as exc:result['authority_error']={'code':exc.code,'message':str(exc)}
        return result
    def windows(self):
        streams=super().windows()
        if not self.authority:return streams
        return self.authority.windows()+streams
    def _binding(self,meta):
        if not self.authority:raise PlatformError('AUTHORITY_UNAVAILABLE','Enable the packaged read-only GNOME authority in a qualified Wayland session; no automatic installation.')
        if not self.portal:raise PlatformError('CONSENT_REQUIRED','Explicit portal consent is required.')
        self.portal.ensure();info=self.authority.resolve(meta);rect=info['bounds'];matches=[]
        state=self.authority.snapshot()
        for stream in self.streams.values():
            props=stream['portal_properties'];position=props.get('position');size=props.get('logical_size',props.get('size'))
            if props.get('source_type')!=1 or not position or not size:continue
            monitor={'x':position[0],'y':position[1],'width':size[0],'height':size[1]}
            if not any(all(m.get(k)==monitor[k] for k in monitor) for m in state['monitors']):continue
            if rect['x']>=monitor['x'] and rect['y']>=monitor['y'] and rect['x']+rect['width']<=monitor['x']+monitor['width'] and rect['y']+rect['height']<=monitor['y']+monitor['height']:
                matches.append((stream,monitor))
        if len(matches)!=1:raise PlatformError('UNBOUND_STREAM','A unique consented monitor stream with exact compositor logical geometry must contain the complete window.')
        stream,monitor=matches[0]
        return info,stream,monitor
    def window(self,meta):
        if meta.get('window_id') in self.streams:return super().window(meta)
        info,stream,monitor=self._binding(meta)
        return self.readers[stream['window_id']],dict(info,stream_id=stream['window_id'],stream_node=stream['node_id'],monitor=monitor)
    def bind(self,meta):
        if meta.get('window_id') in self.streams:return super().bind(meta)
        info,stream,monitor=self._binding(meta)
        return dict(meta,backend=self.name,native_id=info['native_id'],observed_gnome_id=info['native_id'],
            identity_fingerprint=hashlib.sha256(info['window_id'].encode()).hexdigest())
    def pixels(self,meta,cancelled=lambda:False):
        if meta.get('window_id') in self.streams:return super().pixels(meta,cancelled)
        check_cancel(cancelled);reader,info=self.window(meta);before=self.authority.interaction_state()
        if not before.get('available') or before.get('active')!=info['native_id']:raise PlatformError('NOT_FOREGROUND','Cannot prove background GNOME window pixels in a monitor stream; no focus change made.')
        image,frame=reader.capture(cancelled);self.portal.ensure();check_cancel(cancelled)
        after=self.authority.resolve(meta);state=self.authority.interaction_state()
        if after['bounds']!=info['bounds'] or state.get('active')!=info['native_id'] or not state.get('available'):raise PlatformError('STALE_IMAGE','Window moved or focus changed during capture.')
        b=info['bounds'];m=info['monitor'];sx=image.width/m['width'];sy=image.height/m['height']
        crop=(math.floor((b['x']-m['x'])*sx),math.floor((b['y']-m['y'])*sy),math.ceil((b['x']+b['width']-m['x'])*sx),math.ceil((b['y']+b['height']-m['y'])*sy))
        info.update(frame=frame,stream_pixel_size=[image.width,image.height],stream_crop_pixel_offset=list(crop[:2]),
                    stream_logical_size=[m['width'],m['height']],logical_bounds=b,
                    pixel_bounds={'x':crop[0],'y':crop[1],'width':crop[2]-crop[0],'height':crop[3]-crop[1]},origin='window')
        return image.crop(crop),info
    def capture(self,meta,cancelled=lambda:False):
        if meta.get('window_id') in self.streams:return super().capture(meta,cancelled)
        image,info=self.pixels(meta,cancelled);shot,content=encoded_capture(image,info,self.name,info['window_id'])
        shot.update({k:info[k] for k in ('stream_node','stream_pixel_size','stream_crop_pixel_offset','stream_logical_size','monitor','logical_bounds')})
        shot.update(display_fingerprint=self.display_fingerprint(),target_binding='authenticated-gnome-window-and-consented-monitor',coordinate_space='portal-stream-pixels',frame=info['frame'])
        shot['captured_at']=info['frame'].get('received_at',shot['captured_at'])
        return shot,content
    def fresh(self,meta,shot,cancelled=lambda:False):
        check_cancel(cancelled)
        def canonical(value):return value.get('sha256') if isinstance(value,dict) else value
        if shot and canonical(shot.get('display_fingerprint'))!=canonical(self.display_fingerprint()):raise PlatformError('STALE_IMAGE','Compositor monitor layout changed.')
        return super().fresh(meta,shot,cancelled)
    def active(self):
        return self.authority.interaction_state().get('active') if self.authority else None
    def interaction_state(self):
        return self.authority.interaction_state() if self.authority else super().interaction_state()
    def display_fingerprint(self):
        if not self.authority:return super().display_fingerprint()
        state=self.authority.snapshot();layout={'generation':state['generation'],'monitors':state['monitors']}
        return {'available':True,'layout':layout,'sha256':hashlib.sha256(json.dumps(layout,sort_keys=True).encode()).hexdigest()}
    def check(self,meta,cancelled=lambda:False,baseline=None,own_held=False):
        check_cancel(cancelled);info,stream,monitor=self._binding(meta)
        row,state=self.authority.check(meta,cancelled,baseline,own_held)
        return row,state
    def _grant(self,mask):
        if not self.portal or self.portal.devices & mask!=mask:raise PlatformError('DEVICE_DENIED','Reconnect with explicit portal consent for the requested input device.')
    def focus(self,meta,cancelled=lambda:False):
        check_cancel(cancelled);raise PlatformError('FOCUS_UNAVAILABLE','The read-only GNOME bridge does not raise windows. Focus the target explicitly or use AT-SPI semantics.')
    @staticmethod
    def _keysym(char):
        return 0xff0d if char=='\n' else 0xff09 if char=='\t' else ord(char) if ord(char)<0x100 else 0x01000000|ord(char)
    def _release_owned(self,method,codes):
        errors=[]
        for code in reversed(codes):
            try:self.portal.notify(method,'(oa{sv}iu)',(code,0))
            except Exception as exc:errors.append({'code':code,'reason':str(exc)})
        if errors:
            # Try every owned release before closing the entire owned session.
            # A failed D-Bus reply cannot prove that a release reached Mutter.
            try:self.close()
            except Exception as exc:errors.append({'close_error':str(exc)})
        return errors
    def text(self,meta,text,cancelled=lambda:False,focus_guard=lambda:None):
        if len(text)>4096 or '\0' in text:raise PlatformError('INVALID_ARGUMENT','Text must contain at most4096 non-NUL characters.')
        self._grant(1);_,baseline=self.check(meta,cancelled);sent=0;held=None;error=None;presses=0
        try:
            for char in text:
                self.check(meta,cancelled,baseline);focus_guard();self.check(meta,cancelled,baseline)
                held=self._keysym(char);self.portal.notify('NotifyKeyboardKeysym','(oa{sv}iu)',(held,1))
                presses+=1
                self.portal.notify('NotifyKeyboardKeysym','(oa{sv}iu)',(held,0));held=None;sent+=1
                time.sleep(.012)
        except Exception as exc:error=exc
        releases=self._release_owned('NotifyKeyboardKeysym',[] if held is None else [held])
        details={'characters_dispatched':sent,'key_presses_dispatched':presses,'release_errors':releases}
        if error:
            if not presses:
                if hasattr(error,'details'):error.details.update(details)
                raise error
            return dict(details,status='partial',verified=False,code=getattr(error,'code','INPUT_INTERRUPTED'),reason=str(error))
        if releases:return dict(details,status='partial',verified=False,code='INPUT_RELEASE_FAILED')
        return dict(details,status='performed',verified=False,focus_changed=False,pointer_moved=False)
    def key(self,meta,key,cancelled=lambda:False):
        parts=key.split('+');mods={'ctrl':0xffe3,'alt':0xffe9,'shift':0xffe1,'super':0xffeb}
        keys={'enter':0xff0d,'return':0xff0d,'esc':0xff1b,'tab':0xff09,'backspace':0xff08,'delete':0xffff,'left':0xff51,'up':0xff52,'right':0xff53,'down':0xff54,'home':0xff50,'end':0xff57,'pageup':0xff55,'pagedown':0xff56}
        if not 1<=len(parts)<=4 or any(p.lower() not in mods for p in parts[:-1]):raise PlatformError('INVALID_KEY','One supported chord is required.')
        last=parts[-1];symbol=self._keysym(last) if len(last)==1 else keys.get(last.lower())
        if symbol is None:raise PlatformError('INVALID_KEY','Unsupported key name.')
        codes=[mods[p.lower()] for p in parts[:-1]]+[symbol];self._grant(1);_,baseline=self.check(meta,cancelled);held=[];error=None;presses=0
        try:
            for code in codes:
                self.check(meta,cancelled,baseline,own_held=bool(held));held.append(code)
                self.portal.notify('NotifyKeyboardKeysym','(oa{sv}iu)',(code,1))
                presses+=1
        except Exception as exc:error=exc
        releases=self._release_owned('NotifyKeyboardKeysym',held)
        details={'status':'partial' if held else 'failed','key_presses_dispatched':presses,'release_errors':releases}
        if error:
            if hasattr(error,'details'):error.details.update(details)
            raise error
        if releases:raise PlatformError('INPUT_RELEASE_FAILED','Some owned key releases could not be confirmed; portal session closed.',details)
        return {'status':'performed','verified':False,'key_presses_dispatched':presses,'focus_changed':False,'pointer_moved':False}
    def pointer(self,meta,shot,kind,x,y,to_x=None,to_y=None,amount=1,direction='down',cancelled=lambda:False,mouse_button='left',click_count=1):
        self._grant(2);_,baseline=self.check(meta,cancelled);self.fresh(meta,shot,cancelled)
        if kind not in ('click','drag','scroll') or mouse_button not in ('left','middle','right') or not 1<=amount<=10 or not 1<=click_count<=3:raise PlatformError('INVALID_ARGUMENT','Invalid bounded pointer operation.')
        def point(px,py):
            if not (isinstance(px,(int,float)) and isinstance(py,(int,float)) and 0<=px<shot['image_width'] and 0<=py<shot['image_height']):raise PlatformError('OUT_OF_BOUNDS','Point is outside current image.')
            return tuple((shot['stream_crop_pixel_offset'][i]+value*shot['scale_x' if i==0 else 'scale_y'])*shot['stream_logical_size'][i]/shot['stream_pixel_size'][i] for i,value in enumerate((px,py)))
        start=point(x,y);end=point(to_x,to_y) if kind=='drag' else start
        if direction not in ('up','down','left','right'):raise PlatformError('INVALID_ARGUMENT','Invalid wheel direction.')
        button={'left':272,'right':273,'middle':274}[mouse_button];held=False;sent=0;error=None
        def move(p):
            row,state=self.check(meta,cancelled,baseline,own_held=held)
            self.portal.notify('NotifyPointerMotionAbsolute','(oa{sv}udd)',(shot['stream_node'],*p))
            until=time.monotonic()+.2
            while True:
                row,state=self.check(meta,cancelled,baseline,own_held=held)
                actual=state.get('pointer') or {};m=shot['monitor']
                arrived=abs(actual.get('x',-1)-m['x']-p[0])<=1 and abs(actual.get('y',-1)-m['y']-p[1])<=1
                if arrived and state.get('pointer_window_id')==row['native_id']:return
                if time.monotonic()>=until:raise PlatformError('OCCLUDED','Pointer target cannot be proved as the observed window; no button sent.')
                time.sleep(.01)
        try:
            for _ in range(amount if kind=='scroll' else click_count if kind=='click' else 1):
                move(start);self.check(meta,cancelled,baseline,own_held=held)
                if kind=='scroll':self.portal.notify('NotifyPointerAxisDiscrete','(oa{sv}ui)',(0 if direction in ('up','down') else 1,-1 if direction in ('up','left') else 1))
                else:
                    held=True;self.portal.notify('NotifyPointerButton','(oa{sv}iu)',(button,1))
                    if kind=='drag':
                        for step in range(1,13):move(tuple(start[i]+(end[i]-start[i])*step/12 for i in (0,1)));time.sleep(.015)
                    self.portal.notify('NotifyPointerButton','(oa{sv}iu)',(button,0));held=False
                sent+=1
        except Exception as exc:error=exc
        releases=self._release_owned('NotifyPointerButton',[button] if held else [])
        details={'status':'partial' if sent or held else 'failed','actions_sent':sent,'release_errors':releases}
        if error:
            if hasattr(error,'details'):error.details.update(details)
            raise error
        if releases:raise PlatformError('INPUT_RELEASE_FAILED','Owned button release could not be confirmed; portal session closed.',details)
        return {'status':'performed','verified':False,'actions_sent':sent,'focus_changed':False,'pointer_moved':True}
    def close(self):
        self.authority=None;super().close()
