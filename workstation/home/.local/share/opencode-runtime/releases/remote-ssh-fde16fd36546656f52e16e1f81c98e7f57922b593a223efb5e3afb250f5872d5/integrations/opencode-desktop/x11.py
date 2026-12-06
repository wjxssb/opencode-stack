"""X11 window pixels and bounded input; no clipboard, shell, focus-on-observe."""
import base64, ctypes, hashlib, io, math, time, uuid
from Xlib import X, XK, display, error, protocol
from Xlib.ext import composite, xtest
from PIL import Image

class X11Error(Exception):
    def __init__(self, code, message):
        super().__init__(message); self.code=code; self.details={}

class NativeText:
    """Bounded temporary Unicode mappings; libxdo must never allocate scratch keys.

    Slots are entirely empty non-modifier rows. Only adjacent owned rows share a
    request; occupied gaps are never rewritten. A libxdo context is created after
    each preparation so its public xdo.h charcode cache sees the actual mapping.
    """
    MAX_SLOTS=16
    class CharCode(ctypes.Structure):
        _fields_=[('key',ctypes.c_wchar),('code',ctypes.c_ubyte),('symbol',ctypes.c_ulong),
                  ('group',ctypes.c_int),('modmask',ctypes.c_int),('needs_binding',ctypes.c_int)]
    class ContextHead(ctypes.Structure):
        # Stable public prefix only. Ubuntu preserves two obsolete pointer
        # fields after length; upstream removed them, so do not read that tail.
        _fields_=[('display',ctypes.c_void_p),('display_name',ctypes.c_void_p),('charcodes',ctypes.c_void_p),
                  ('length',ctypes.c_int)]
    class XkbState(ctypes.Structure):
        _fields_=[('group',ctypes.c_ubyte),('locked_group',ctypes.c_ubyte),
            ('base_group',ctypes.c_ushort),('latched_group',ctypes.c_ushort),
            ('mods',ctypes.c_ubyte),('base_mods',ctypes.c_ubyte),('latched_mods',ctypes.c_ubyte),
            ('locked_mods',ctypes.c_ubyte),('compat_state',ctypes.c_ubyte),('grab_mods',ctypes.c_ubyte),
            ('compat_grab_mods',ctypes.c_ubyte),('lookup_mods',ctypes.c_ubyte),
            ('compat_lookup_mods',ctypes.c_ubyte),('ptr_buttons',ctypes.c_ushort)]
    def __init__(self,text,guard=lambda:None):
        if not isinstance(text,str) or len(text)>4096 or any(c=='\0' or 0xd800<=ord(c)<=0xdfff for c in text):
            raise X11Error('INVALID_ARGUMENT','Expected at most 4096 Unicode scalar values without NUL.')
        self.text=text;self.guard=guard;self.position=0;self.end=0
        self.handle=None;self.d=None;self.native_display=None;self.lease_fd=None;self.owned={};self.preparing=False;self.expected=None;self.cache={};self.closed=False
        self.preparations=0;self.mapping_requests=0;self.native_calls=0
        self.lib=ctypes.CDLL('libxdo.so.3')
        self.lib.xdo_new_with_opened_display.argtypes=[ctypes.c_void_p,ctypes.c_char_p,ctypes.c_int]
        self.lib.xdo_new_with_opened_display.restype=ctypes.c_void_p
        self.lib.xdo_send_keysequence_window.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_char_p,ctypes.c_uint]
        self.lib.xdo_send_keysequence_window.restype=ctypes.c_int
        self.lib.xdo_free.argtypes=[ctypes.c_void_p];self.lib.xdo_free.restype=None
        self.xlib=ctypes.CDLL('libX11.so.6')
        self.xlib.XOpenDisplay.argtypes=[ctypes.c_char_p];self.xlib.XOpenDisplay.restype=ctypes.c_void_p
        self.xlib.XCloseDisplay.argtypes=[ctypes.c_void_p];self.xlib.XCloseDisplay.restype=ctypes.c_int
        self.xlib.XkbGetState.argtypes=[ctypes.c_void_p,ctypes.c_uint,ctypes.POINTER(self.XkbState)]
        self.xlib.XkbGetState.restype=ctypes.c_int
        try:
            self.guard();self._lease();self.d=display.Display()
            self.native_display=self.xlib.XOpenDisplay(None)
            if not self.native_display:raise X11Error('INPUT_UNAVAILABLE','Cannot read native keyboard group authority.')
            self._group_zero()
            self.low=int(self.d.display.info.min_keycode);self.high=int(self.d.display.info.max_keycode)
            self.original=self._rows();self.width=len(self.original[0])
            if not 1<=self.width<=32 or any(len(row)!=self.width for row in self.original):
                raise X11Error('KEYMAP_UNSUPPORTED','Unsupported keyboard mapping shape.')
            self.modifiers=self._modifiers()
            if text:self._prepare()
        except BaseException:
            self.close();raise
    def _lease(self):
        import os,stat,fcntl
        runtime=os.environ.get('XDG_RUNTIME_DIR','/run/user/'+str(os.getuid()))
        number=os.environ.get('DISPLAY','').rsplit(':',1)[-1].split('.',1)[0]
        if not number.isdecimal():raise X11Error('INPUT_UNAVAILABLE','Cannot identify local display mapping lease.')
        base=directory=None
        try:
            base=os.open(runtime,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            info=os.fstat(base)
            if info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=0o700:
                raise X11Error('INPUT_UNAVAILABLE','Text mapping requires an owned private runtime directory.')
            try:os.mkdir('opencode-native-text',0o700,dir_fd=base)
            except FileExistsError:pass
            directory=os.open('opencode-native-text',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=base)
            info=os.fstat(directory)
            if info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=0o700:
                raise X11Error('INPUT_UNAVAILABLE','Text mapping lease directory is not private.')
            fd=os.open('display-'+number+'.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600,dir_fd=directory)
            try:
                info=os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or stat.S_IMODE(info.st_mode)!=0o600:
                    raise X11Error('INPUT_UNAVAILABLE','Untrusted text mapping lease file.')
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:raise X11Error('BUSY','Another desktop process owns temporary text mappings; no input sent.')
                self.lease_fd=fd;fd=None
            finally:
                if fd is not None:os.close(fd)
        except X11Error:raise
        except OSError as exc:raise X11Error('INPUT_UNAVAILABLE','Cannot establish private nonblocking text mapping lease.') from exc
        finally:
            if directory is not None:os.close(directory)
            if base is not None:os.close(base)
    def _rows(self):
        return tuple(tuple(int(k) for k in row) for row in self.d.get_keyboard_mapping(self.low,self.high-self.low+1))
    def _modifiers(self):
        return tuple(tuple(int(k) for k in row) for row in self.d.get_modifier_mapping())
    def _group_zero(self):
        state=self.XkbState()
        if self.xlib.XkbGetState(self.native_display,0x0100,ctypes.byref(state))!=0:
            raise X11Error('INPUT_UNAVAILABLE','Cannot verify current native keyboard group.')
        if any(getattr(state,k) for k in ('group','locked_group','base_group','latched_group')):
            raise X11Error('INPUT_UNAVAILABLE','Literal native text currently requires unlatched keyboard group zero; no user layout is switched.')
    @staticmethod
    def _ranges(values):
        groups=[]
        for code in sorted(values):
            if groups and groups[-1][-1]+1==code:groups[-1].append(code)
            else:groups.append([code])
        return groups
    def _write(self,values):
        for group in self._ranges(values):
            self.d.change_keyboard_mapping(group[0],[values[k] for k in group]);self.mapping_requests+=1
        self.d.sync()
    def _unchanged(self):
        if self._rows()!=self.expected or self._modifiers()!=self.modifiers:
            raise X11Error('KEYMAP_CHANGED','Keyboard mapping changed externally; remaining native text stopped.')
    @staticmethod
    def _normalized_row(row,requested):
        # Xorg may duplicate levels or discard redundant tail groups. Never
        # accept any different symbol, changed width or missing first symbol.
        return len(row)==len(requested) and row[0]==requested[0] and all(v in (0,requested[0]) for v in row)
    def _cache_codes(self):
        head=ctypes.cast(self.handle,ctypes.POINTER(self.ContextHead)).contents
        if head.display!=self.native_display or not head.charcodes or not 0<head.length<=(self.high-self.low+1)*self.width:
            raise X11Error('INPUT_UNAVAILABLE','Native key cache layout/identity does not match the prepared keyboard.')
        array=ctypes.cast(head.charcodes,ctypes.POINTER(self.CharCode));result={}
        for i in range(head.length):
            row=array[i]
            if not self.low<=row.code<=self.high or not 0<=row.group<=3 or not 0<=row.modmask<=255:
                raise X11Error('INPUT_UNAVAILABLE','Native key cache entry violates the inspected public ABI.')
            if row.symbol not in result:result[row.symbol]=(row.code,row.group,row.modmask,row.needs_binding)
        return result
    def _prepare(self):
        self.guard();self._group_zero()
        if self._rows()!=self.original or self._modifiers()!=self.modifiers:
            raise X11Error('KEYMAP_CHANGED','Keyboard changed before preparation; no mapping or input sent.')
        if any(self.d.query_keymap()):raise X11Error('USER_INPUT_ACTIVE','A key is held; no temporary mapping prepared.')
        excluded={k for row in self.modifiers for k in row}
        slots=[self.low+i for i,row in enumerate(self.original) if not any(row) and self.low+i not in excluded][:self.MAX_SLOTS]
        symbols=[];end=self.position
        while end<len(self.text):
            c=self.text[end];symbol=0xff0d if c=='\n' else 0x01000000+ord(c)
            if c!='\n' and symbol not in symbols:
                if len(symbols)==len(slots):break
                symbols.append(symbol)
            end+=1
        if end==self.position:raise X11Error('INPUT_UNAVAILABLE','No truly empty non-modifier keyboard slot is available.')
        assigned={code:(symbol,)*self.width for code,symbol in zip(slots,symbols)}
        self.guard()
        if self._rows()!=self.original or self._modifiers()!=self.modifiers or any(self.d.query_keymap()):
            raise X11Error('KEYMAP_CHANGED','Keyboard authority changed before temporary mapping.')
        # Mark ownership before a request so partial preparation still cleans up.
        self._group_zero();self.owned=assigned;self.preparing=True
        self._write(assigned)
        actual=self._rows();expected=list(self.original)
        for code,row in assigned.items():
            if not self._normalized_row(actual[code-self.low],row):
                raise X11Error('KEYMAP_CHANGED','Temporary mapping readback contains an unexpected symbol.')
            expected[code-self.low]=actual[code-self.low]
        self.owned={code:actual[code-self.low] for code in assigned};self.preparing=False
        self.expected=tuple(expected);self._unchanged();self.guard()
        self.handle=self.lib.xdo_new_with_opened_display(self.native_display,None,0)
        if not self.handle:raise X11Error('INPUT_UNAVAILABLE','Cannot initialize native XTest text input.')
        cache=self._cache_codes();required={0xff0d if c=='\n' else 0x01000000+ord(c) for c in self.text[self.position:end]}
        for symbol in required:
            value=cache.get(symbol)
            if not value or value[1:]!=(0,0,0) or (symbol!=0xff0d and assigned.get(value[0])!=(symbol,)*self.width):
                raise X11Error('INPUT_UNAVAILABLE','Native key cache cannot send prepared symbol without hidden scratch mapping.')
        self.cache={symbol:cache[symbol] for symbol in required};self.end=end;self.preparations+=1
        self._unchanged();self.guard();self._group_zero()
    def _restore(self):
        if self.handle:self.lib.xdo_free(self.handle);self.handle=None
        if not self.owned:return
        live=self._rows();modifiers={k for row in self._modifiers() for k in row}
        restored={};conflicts=[]
        for code,row in self.owned.items():
            current=live[code-self.low]
            if current==self.original[code-self.low]:continue
            matches=current==row or (self.preparing and self._normalized_row(current,row))
            if not matches or code in modifiers:
                conflicts.append(code);continue
            restored[code]=self.original[code-self.low]
        self._write(restored);self.owned={};self.preparing=False
        after=self._rows()
        if conflicts or any(after[code-self.low]!=row for code,row in restored.items()):
            raise X11Error('KEYMAP_RESTORE_CONFLICT','Temporary keyboard slot changed externally or became a modifier; newer mapping was preserved. Inspect keyboard before continuing.')
    def send(self,char):
        if self.closed or self.position>=len(self.text) or char!=self.text[self.position]:
            raise X11Error('INVALID_ARGUMENT','Native text must consume its original bounded scalar sequence exactly once.')
        if self.position==self.end:self._restore();self._prepare()
        self._unchanged();self.guard()
        if any(self.d.query_keymap()):raise X11Error('USER_INPUT_ACTIVE','A key is held; remaining native text stopped.')
        self.guard()
        self._group_zero()
        self.guard()
        # Full Unicode spelling bypasses legacy ASCII Pinyin composition.
        # Cache verification above guarantees no hidden libxdo scratch binding.
        symbol=b'Return' if char=='\n' else f'0x{0x01000000+ord(char):08x}'.encode('ascii')
        accepted=self.lib.xdo_send_keysequence_window(self.handle,0,symbol,24000)==0
        self.native_calls+=1;self._unchanged()
        if accepted:self.position+=1
        return accepted
    def close(self):
        if self.closed:return
        self.closed=True
        try:
            if self.d:self._restore()
        finally:
            try:
                try:
                    if self.d:self.d.close();self.d=None
                finally:
                    if self.native_display:self.xlib.XCloseDisplay(self.native_display);self.native_display=None
            finally:
                if self.lease_fd is not None:
                    import os
                    os.close(self.lease_fd);self.lease_fd=None

class X11:
    def __init__(self):
        self.d=display.Display(); self.root=self.d.screen().root
        self.tokens={}; self.nonce=uuid.uuid4().hex[:12]
    def prop(self,w,name):
        p=w.get_full_property(self.d.intern_atom(name),X.AnyPropertyType)
        return p.value if p else []
    def active(self):
        p=self.prop(self.root,'_NET_ACTIVE_WINDOW'); return int(p[0]) if len(p) else 0
    def info(self,w):
        g=w.get_geometry(); p=self.root.translate_coords(w,0,0)
        pid=self.prop(w,'_NET_WM_PID'); title=self.prop(w,'_NET_WM_NAME')
        title=title.decode('utf-8','replace') if isinstance(title,bytes) else (w.get_wm_name() or '')
        states=[self.d.get_atom_name(int(x)) for x in self.prop(w,'_NET_WM_STATE')]
        return {'xid':w.id,'pid':int(pid[0]) if len(pid) else 0,'title':title,
                'pixel_bounds':{'x':p.x,'y':p.y,'width':g.width,'height':g.height},
                'mapped':w.get_attributes().map_state==X.IsViewable,'states':states,
                'active':self.active()==w.id}
    def windows(self):
        result=[]
        for xid in self.prop(self.root,'_NET_CLIENT_LIST'):
            try:
                w=self.d.create_resource_object('window',int(xid)); info=self.info(w)
                token=f'x11:{self.nonce}:{w.id:x}'
                self.tokens[token]=(w.id,info['pid'])
                result.append(dict(info,window_id=token))
            except error.XError: continue
        return result
    def window(self,meta):
        if meta.get('window_id','').startswith('x11:'):
            key=meta['window_id']; record=self.tokens.get(key)
            if record is None: raise X11Error('STALE_WINDOW','List windows again; unknown server-scoped window.')
            candidates=[x for x in self.windows() if x['window_id']==key and (x['xid'],x['pid'])==record]
        else:
            candidates=[x for x in self.windows() if x['pid']==meta['pid'] and x['title']==meta['title']]
        if len(candidates)!=1: raise X11Error('AMBIGUOUS_WINDOW','Expected exactly one live X11 window for PID and title.')
        info=candidates[0]
        if meta.get('observed_xid',info['xid'])!=info['xid']:
            raise X11Error('STALE_WINDOW','Observed window was replaced; observe the new window before input.')
        return self.d.create_resource_object('window',info['xid']),info
    def pixels(self,meta):
        w,info=self.window(meta)
        if not info['mapped'] or '_NET_WM_STATE_HIDDEN' in info['states']:
            raise X11Error('MINIMIZED','Minimized windows have no reliable current pixmap; semantic observation remains available.')
        pix=None
        try:
            pix=w.composite_name_window_pixmap(); g=pix.get_geometry()
            if g.depth not in (24,32): raise X11Error('PIXEL_FORMAT','Only verified 24/32-bit X11 pixels are supported.')
            raw=pix.get_image(0,0,g.width,g.height,X.ZPixmap,0xffffffff)
            if len(raw.data)!=g.width*g.height*4: raise X11Error('PIXEL_FORMAT','Unsupported pixel stride.')
            im=Image.frombytes('RGB',(g.width,g.height),raw.data,'raw','BGRX')
            return im,info
        except error.XError as exc: raise X11Error('CAPTURE_FAILED',str(exc)) from exc
        finally:
            if pix is not None: pix.free()
    def capture(self,meta):
        im,info=self.pixels(meta); original=im.size
        digest=hashlib.sha256(im.tobytes()).hexdigest()
        im.thumbnail((1600,1600)); b=io.BytesIO(); im.save(b,format='PNG')
        data=b.getvalue()
        encoded=base64.b64encode(data).decode('ascii')
        # Current OpenCode's pass-through limit counts the BASE64 string, not
        # raw PNG bytes. Keep coordinate metadata bound to this exact image.
        if len(encoded)>5*1024*1024: raise X11Error('IMAGE_TOO_LARGE','Encoded PNG exceeds the current image transport budget; use a smaller window.')
        receipt={'backend':'x11-composite','focus_changed':False,'pointer_moved':False,
                 'captured_at':time.time(),'pixel_bounds':info['pixel_bounds'],
                 'source_width':original[0],'source_height':original[1],
                 'image_width':im.width,'image_height':im.height,
                 'scale_x':original[0]/im.width,'scale_y':original[1]/im.height,
                 'origin':'client-window','sha256':digest,'xid':info['xid'],
                 'dialogs':'Separate top-level dialogs are listed by desktop_windows; inspect them too.'}
        return receipt,{'type':'image','mimeType':'image/png','data':encoded}
    def check(self,meta,cancelled):
        if cancelled(): raise X11Error('CANCELLED','No further input was sent.')
        w,info=self.window(meta)
        if self.active()!=w.id: raise X11Error('FOCUS_LOST','Target is no longer foreground; stopped input. Observe before retrying.')
        return w,info
    def server_time(self,cancelled):
        # A real server timestamp lets Mutter reject a delayed activation after
        # newer user input. CurrentTime would be replaced at *processing* time
        # and could turn a queued, timed-out request into a later focus steal.
        window=None
        try:
            if cancelled():raise X11Error('CANCELLED','Cancelled before focus timestamp.')
            window=self.root.create_window(0,0,1,1,0,X.CopyFromParent,X.InputOnly,
                X.CopyFromParent,event_mask=X.PropertyChangeMask)
            atom=self.d.intern_atom('_OPENCODE_FOCUS_TIMESTAMP')
            window.change_property(atom,self.d.intern_atom('INTEGER'),32,[0])
            self.d.sync();deadline=time.monotonic()+.25
            while time.monotonic()<deadline:
                if cancelled():raise X11Error('CANCELLED','Cancelled during focus timestamp.')
                while self.d.pending_events():
                    if cancelled():raise X11Error('CANCELLED','Cancelled while reading focus timestamp events.')
                    if time.monotonic()>=deadline:raise X11Error('FOCUS_TIME_UNAVAILABLE','X11 timestamp event budget exceeded; no focus request sent.')
                    event=self.d.next_event()
                    if cancelled():raise X11Error('CANCELLED','Cancelled after reading focus timestamp event.')
                    if event.type==X.PropertyNotify and event.window.id==window.id and event.atom==atom:
                        if int(event.time):return int(event.time)
                    elif event.type==X.MappingNotify:self.d.refresh_keyboard_mapping(event)
                time.sleep(.005)
            raise X11Error('FOCUS_TIME_UNAVAILABLE','No current X11 timestamp; no focus request sent.')
        finally:
            if window is not None:window.destroy();self.d.flush()
    def focus(self,meta,cancelled):
        if cancelled(): raise X11Error('CANCELLED','Cancelled before focus.')
        before=self.active()
        w,info=self.window(meta)
        if before==w.id:
            if cancelled():raise X11Error('CANCELLED','Cancelled while checking current focus.')
            if self.active()!=before:raise X11Error('USER_TAKEOVER','Focus changed during validation; no request sent.')
            if cancelled():raise X11Error('CANCELLED','Cancelled after current-focus validation.')
            return {'status':'verified','focus_changed':False,'pointer_moved':False}
        timestamp=self.server_time(cancelled)
        # EWMH source 2 is a controller acting on explicit user intent (as in
        # xdotool), not a background app asking to steal focus. The WM can
        # still deny it. Never force XSetInputFocus or retry the request.
        e=protocol.event.ClientMessage(window=w,client_type=self.d.intern_atom('_NET_ACTIVE_WINDOW'),data=(32,[2,timestamp,0,0,0]))
        if cancelled(): raise X11Error('CANCELLED','Cancelled before focus dispatch.')
        if self.active()!=before: raise X11Error('USER_TAKEOVER','Focus changed while preparing the request; no focus request sent.')
        if cancelled(): raise X11Error('CANCELLED','Cancelled after focus validation; no request sent.')
        self.root.send_event(e,event_mask=X.SubstructureRedirectMask|X.SubstructureNotifyMask); self.d.sync()
        for _ in range(80):
            if cancelled(): raise X11Error('CANCELLED','Stopped waiting for focus; the single activation request may be pending. Do not replay or send input.')
            active=self.active()
            if cancelled(): raise X11Error('CANCELLED','Stopped after focus read; the single activation request may be pending. Do not replay or send input.')
            if active not in (before,w.id):raise X11Error('USER_TAKEOVER','Another window gained focus; stopped waiting. The single activation request may still be pending; do not replay or send input.')
            if active==w.id: return {'status':'verified','focus_changed':before!=w.id,'pointer_moved':False}
            time.sleep(.025)
        raise X11Error('FOCUS_DENIED','Window manager did not confirm activation within the wait bound. The request may be pending; do not blindly retry or send input.')
    def fresh(self,meta,shot):
        if not shot or time.time()-shot['captured_at']>60: raise X11Error('STALE_IMAGE','Observe with screenshot before coordinate input.')
        im,info=self.pixels(meta)
        if info['xid']!=shot['xid'] or info['pixel_bounds']!=shot['pixel_bounds'] or hashlib.sha256(im.tobytes()).hexdigest()!=shot['sha256']:
            raise X11Error('STALE_IMAGE','Window content, position or scale changed. Re-observe; no coordinate input sent.')
        return info
    def point(self,shot,x,y):
        if not (0<=x<shot['image_width'] and 0<=y<shot['image_height']): raise X11Error('OUT_OF_BOUNDS','Point is outside returned image.')
        b=shot['pixel_bounds']; return b['x']+min(shot['source_width']-1,math.floor(x*shot['scale_x'])),b['y']+min(shot['source_height']-1,math.floor(y*shot['scale_y']))
    def pointer(self,meta,shot,kind,x,y,to_x=None,to_y=None,amount=1,direction='down',cancelled=lambda:False,mouse_button='left',click_count=1):
        self.check(meta,cancelled); self.fresh(meta,shot)
        start=self.point(shot,x,y); end=self.point(shot,to_x,to_y) if kind=='drag' else start
        if self.root.query_pointer().mask & (X.Button1Mask|X.Button2Mask|X.Button3Mask|X.Button4Mask|X.Button5Mask):
            raise X11Error('USER_INPUT_ACTIVE','A mouse button is held; no pointer input injected.')
        # Pointer input requires the target at the actual point, not merely active.
        previous=None
        def move(pt):
            nonlocal previous
            self.check(meta,cancelled)
            pointer=self.root.query_pointer()
            if previous is not None and (pointer.root_x,pointer.root_y)!=previous:
                raise X11Error('USER_INPUT_ACTIVE','Pointer moved independently; stopped remaining input.')
            self.d.xtest_fake_input(X.MotionNotify,x=pt[0],y=pt[1]); self.d.sync()
            previous=pt
            child=self.root.query_pointer().child
            for _ in range(20):
                if not child or child.id==shot['xid']:break
                child=child.query_pointer().child
            if not child or child.id!=shot['xid']: raise X11Error('OCCLUDED','Another window covers this point; no button sent.')
        button={'left':1,'middle':2,'right':3}[mouse_button] if kind in ('click','drag') else {'up':4,'down':5,'left':6,'right':7}[direction]
        held=False; count=0
        try:
            move(start)
            for i in range(amount if kind=='scroll' else click_count if kind=='click' else 1):
                move(start) # Recheck pointer ownership and actual window at every wheel event.
                self.check(meta,cancelled); self.d.xtest_fake_input(X.ButtonPress,button); held=True; self.d.sync()
                if kind=='drag':
                    for step in range(1,13):
                        move((round(start[0]+(end[0]-start[0])*step/12),round(start[1]+(end[1]-start[1])*step/12)));time.sleep(.015)
                self.d.xtest_fake_input(X.ButtonRelease,button);held=False;self.d.sync();count+=1
            return {'status':'performed','verified':False,'pointer_moved':True,'focus_changed':False,'actions_sent':count,'verification':'Read state or screenshot before deciding completion; never blindly replay.'}
        except X11Error as e:
            e.details={'status':'partial' if count or held else 'failed','actions_sent':count,'pointer_moved':previous is not None,'verification':'Observe state; never automatically replay a partially dispatched action.'}
            raise
        finally:
            if held: self.d.xtest_fake_input(X.ButtonRelease,button);self.d.sync()
    def text(self,meta,text,cancelled=lambda:False,focus_guard=lambda:None):
        if len(text)>4096:raise X11Error('INVALID_ARGUMENT','Physical typing is bounded to 4096 characters. Prefer semantic set_text.')
        if '\0' in text:raise X11Error('INVALID_ARGUMENT','NUL cannot be represented by native key input.')
        pointer=self.root.query_pointer();pointer_start=(pointer.root_x,pointer.root_y)
        def input_guard():
            self.check(meta,cancelled);focus_guard()
            if any(self.d.query_keymap()):raise X11Error('USER_INPUT_ACTIVE','A user key is held; remaining text stopped.')
            pointer=self.root.query_pointer()
            if (pointer.root_x,pointer.root_y)!=pointer_start or pointer.mask & (X.Button1Mask|X.Button2Mask|X.Button3Mask|X.Button4Mask|X.Button5Mask):
                raise X11Error('USER_INPUT_ACTIVE','Pointer input changed during native text; remaining text stopped.')
            # Remote semantic and X reads above may yield to a takeover.
            self.check(meta,cancelled)
        input_guard()
        sender=NativeText(text,guard=input_guard);sent=0
        try:
            for char in text:
                try:
                    input_guard()
                    accepted=sender.send(char)
                    if not accepted:return {'status':'partial' if sent else 'failed','characters_dispatched':sent,'verified':False,'reason':'Input backend rejected a character; inspect field before continuation.'}
                    sent+=1
                except Exception as e:
                    if not sent:raise
                    return {'status':'partial','characters_dispatched':sent,'verified':False,'code':getattr(e,'code',type(e).__name__),'reason':'Cancelled or target/focus changed; remaining text stopped. Read field before continuing.'}
            return {'status':'performed','characters_dispatched':sent,'verified':False,'focus_changed':False,'pointer_moved':False,'verification':'Native XTest events sent; read field to confirm actual Unicode handling.'}
        finally:
            try:sender.close()
            except X11Error as exc:
                exc.details.update(status='unknown',characters_dispatched=sent,replay=False,
                    message='Input may have occurred before keyboard mapping cleanup failed; inspect current state before continuing.')
                raise
    def key(self,meta,key,cancelled=lambda:False):
        # One chord only. No shell, bulk text, clipboard, or permanently held key.
        names=key.split('+')
        if not 1<=len(names)<=4: raise X11Error('INVALID_KEY','Send one bounded key chord.')
        aliases={'ctrl':'Control_L','alt':'Alt_L','shift':'Shift_L','super':'Super_L','enter':'Return','return':'Return','esc':'Escape','tab':'Tab','backspace':'BackSpace'}
        codes=[]
        for n in names:
            symbol=XK.string_to_keysym(aliases.get(n.lower(),n));code=self.d.keysym_to_keycode(symbol)
            if not code: raise X11Error('INVALID_KEY','Key is not in the current keyboard map.')
            codes.append(code)
        current=self.d.query_keymap()
        if any(current): raise X11Error('USER_INPUT_ACTIVE','A physical key is held; no keys injected.')
        held=[]
        try:
            for code in codes:
                self.check(meta,cancelled);self.d.xtest_fake_input(X.KeyPress,code);held.append(code);self.d.sync()
            return {'status':'performed','verified':False,'focus_changed':False,'pointer_moved':False,'verification':'Key events sent; verify application result before repeating.'}
        except X11Error as e:
            e.details={'status':'partial' if held else 'failed','keys_dispatched':len(held),'verification':'Observe application state before deciding continuation.'}
            raise
        finally:
            for code in reversed(held): self.d.xtest_fake_input(X.KeyRelease,code)
            self.d.sync()
