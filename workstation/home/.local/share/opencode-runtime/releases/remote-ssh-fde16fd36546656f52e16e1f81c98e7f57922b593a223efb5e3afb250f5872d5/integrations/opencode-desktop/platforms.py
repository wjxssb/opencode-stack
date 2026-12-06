"""Deterministic desktop selection; never treat Xwayland as a Wayland backend."""
import hashlib, json, os

class PlatformError(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code, self.details = code, details or {}

class X11Adapter:
    name = 'x11'
    def __init__(self):
        from x11 import X11
        self.backend = X11();self.closed=False
    def __getattr__(self, name):
        if self.__dict__.get('closed',False):raise PlatformError('SESSION_CLOSED','X11 adapter closed; explicitly connect again.')
        return getattr(self.backend, name)
    def windows(self):
        if self.__dict__.get('closed',False):return []
        return [dict(row,native_id=row['xid'],backend=self.name) for row in self.backend.windows()]
    def bind(self,meta):
        if self.__dict__.get('closed',False):raise PlatformError('SESSION_CLOSED','X11 adapter closed; explicitly connect again.')
        _,info=self.backend.window(meta)
        identity=f"x11:{self.backend.nonce}:{info['xid']}:{info['pid']}"
        return dict(meta,backend=self.name,native_id=info['xid'],observed_xid=info['xid'],
                    identity_fingerprint=hashlib.sha256(identity.encode()).hexdigest())
    def capture(self,meta,cancelled=lambda:False):
        if cancelled():raise PlatformError('CANCELLED','Cancelled before window capture.')
        bound=self.bind(meta);shot,content=self.backend.capture(bound)
        if cancelled():raise PlatformError('CANCELLED','Cancelled during window capture; image discarded.')
        shot.update(native_id=bound['native_id'],identity_fingerprint=bound['identity_fingerprint'],
                    display_fingerprint=self.display_fingerprint())
        return shot,content
    def fresh(self,meta,shot,cancelled=lambda:False):
        if self.__dict__.get('closed',False):raise PlatformError('SESSION_CLOSED','X11 adapter closed; explicitly connect again.')
        if cancelled():raise PlatformError('CANCELLED','Cancelled before image validation.')
        result=self.backend.fresh(meta,shot)
        if cancelled():raise PlatformError('CANCELLED','Cancelled during image validation.')
        return result
    def capabilities(self):
        active=not self.__dict__.get('closed',False)
        return {'platform':'x11','window_identity':active,'capture':active,'physical_input':active,
                'focus_query':active,'consent_required':False,'connected':active}
    def connect(self, cancelled=lambda:False, **kwargs):
        if cancelled():raise PlatformError('CANCELLED','Cancelled before connection.')
        if self.__dict__.get('closed',False):
            from x11 import X11
            self.backend=X11();self.closed=False
        return self.capabilities()
    def interaction_state(self):
        if self.__dict__.get('closed',False):return {'available':False,'active':None,'pointer':None,'held_input':None}
        from Xlib import X
        pointer=self.backend.root.query_pointer()
        return {'available':True,'active':self.backend.active(),
                'pointer':{'x':int(pointer.root_x),'y':int(pointer.root_y)},
                'held_input':bool(any(self.backend.d.query_keymap()) or pointer.mask &
                    (X.Button1Mask|X.Button2Mask|X.Button3Mask|X.Button4Mask|X.Button5Mask))}
    def display_fingerprint(self):
        if self.__dict__.get('closed',False):raise PlatformError('SESSION_CLOSED','X11 adapter closed; explicitly connect again.')
        root=self.backend.root.get_geometry()
        layout={'width':int(root.width),'height':int(root.height),'monitors':[]}
        try:
            monitors=self.backend.root.xrandr_get_monitors(True).monitors
            layout['monitors']=[{key:int(getattr(m,key)) for key in
                ('name','x','y','width_in_pixels','height_in_pixels','width_in_millimeters','height_in_millimeters')} for m in monitors]
        except (AttributeError,TypeError):
            layout['monitor_query']='unavailable'
        return {'layout':layout,'sha256':hashlib.sha256(json.dumps(layout,sort_keys=True).encode()).hexdigest()}
    def close(self):
        if not self.__dict__.get('closed',False):self.backend.d.close()
        self.closed=True

def create_platform(env=None):
    env = os.environ if env is None else env
    session = env.get('XDG_SESSION_TYPE','').strip().lower()
    if session == 'wayland' or (not session and env.get('WAYLAND_DISPLAY')):
        from wayland import Sway, Wayland, GnomeWayland
        if env.get('SWAYSOCK'):
            return Sway(env=env)
        if 'gnome' in env.get('XDG_CURRENT_DESKTOP','').lower().split(':'):
            return GnomeWayland(env=env)
        return Wayland(env=env)
    if session == 'x11' or (not session and env.get('DISPLAY')):
        return X11Adapter()
    raise PlatformError('PLATFORM_UNAVAILABLE','No supported explicit desktop session; refusing an inferred X11 fallback.',{'session_type':session or None})
