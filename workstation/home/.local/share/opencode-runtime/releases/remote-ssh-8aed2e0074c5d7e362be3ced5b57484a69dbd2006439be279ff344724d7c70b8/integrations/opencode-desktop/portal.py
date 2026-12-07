"""Official XDG ScreenCast/RemoteDesktop client, bounded request lifecycle.

No persistent restore token, clipboard, shell extension, or global input device.
Only connect() opens consent. Each transport owns its D-Bus connection/context.
"""
import os, time, uuid
from platforms import PlatformError

BUS='org.freedesktop.portal.Desktop'
PATH='/org/freedesktop/portal/desktop'
SC='org.freedesktop.portal.ScreenCast'
RD='org.freedesktop.portal.RemoteDesktop'
REQUEST='org.freedesktop.portal.Request'
SESSION='org.freedesktop.portal.Session'

GSTVIDEO_TYPELIB_SHA256='976ffa4a5c07ea163648c249ae0a3ce1a8d5f61745afd6f037f393cd80dd00ac'
def prepare_local_typelib():
    """Only the Wayland code path adds this verified release-local typelib."""
    import hashlib,pathlib
    path=pathlib.Path(__file__).with_name('typelibs')/'GstVideo-1.0.typelib'
    if not path.exists():return False
    if hashlib.sha256(path.read_bytes()).hexdigest()!=GSTVIDEO_TYPELIB_SHA256:
        raise PlatformError('DEPENDENCY_INTEGRITY','Release-local GstVideo typelib hash differs from the verified package.')
    import gi
    gi.require_version('GIRepository','2.0')
    from gi.repository import GIRepository
    GIRepository.Repository.prepend_search_path(str(path.parent))
    return True

def probe_readiness(env,gnome=False):
    """Read-only dependency/service probe. Never StartServiceByName or consent."""
    import importlib.util,pathlib
    dependencies={'python_gi':importlib.util.find_spec('gi') is not None,
                  'pillow':importlib.util.find_spec('PIL') is not None,
                  'gstreamer':False,'gstvideo':False,'pipewiresrc':False,'appsink':False}
    errors=[]
    if dependencies['python_gi']:
        try:
            import gi
            prepare_local_typelib()
            gi.require_version('Gst','1.0')
            from gi.repository import Gst
            Gst.init(None);dependencies['gstreamer']=True
            dependencies['pipewiresrc']=bool(Gst.ElementFactory.find('pipewiresrc'))
            dependencies['appsink']=bool(Gst.ElementFactory.find('appsink'))
            gi.require_version('GstVideo','1.0')
            from gi.repository import GstVideo
            dependencies['gstvideo']=GstVideo is not None
        except (ImportError,ValueError,PlatformError) as exc:errors.append(str(exc))
    result={'dependencies':dependencies,'capture_dependencies_ready':all(dependencies.values()),
            'missing_dependencies':[k for k,v in dependencies.items() if not v],
            'dependency_errors':errors,'consent_requested':False,
            'setup_packages':['python3-gi','python3-pil','gir1.2-gstreamer-1.0','gir1.2-gst-plugins-base-1.0','gstreamer1.0-pipewire','gstreamer1.0-plugins-base','xdg-desktop-portal','xdg-desktop-portal-gnome' if gnome else 'a compatible desktop portal backend'],
            'setup':'Install missing optional platform dependencies explicitly, then request desktop_session connect. This probe never installs, enables extensions, changes input permissions or prompts for consent.'}
    address=env.get('DBUS_SESSION_BUS_ADDRESS');probe=None
    result['portal']={'available':False,'reason':'No explicit session D-Bus address.'}
    if gnome:result['gnome_authority']={'available':False,'extension_packaged':pathlib.Path(__file__).with_name('gnome-extension').joinpath('extension.js').is_file(),'reason':'No authenticated companion checked.'}
    if address and dependencies['python_gi']:
        try:
            probe=Portal(address)
            def bus(method,signature,args):return probe.connection.call_sync('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus',method,probe.GLib.Variant(signature,args),None,probe.Gio.DBusCallFlags.NONE,500,None).unpack()[0]
            running=bus('NameHasOwner','(s)',(BUS,));activatable=BUS in bus('ListActivatableNames','()',())
            result['portal']={'available':bool(running or activatable),'running':running,'activatable':activatable,'service_started_by_probe':False}
            if gnome:
                try:
                    authority=GnomeAuthority(probe);state=authority.interaction_state()
                    result['gnome_authority'].update(available=True,trusted=True,held_input_known=bool(state.get('held_input_known')),input_state_reason=state.get('input_state_reason'))
                except PlatformError as exc:result['gnome_authority'].update(reason=str(exc),code=exc.code)
        except Exception as exc:result['portal']={'available':False,'reason':str(exc)}
        finally:
            if probe:probe.close()
    return result

class Portal:
    def __init__(self, address=None):
        import gi
        from gi.repository import Gio, GLib
        self.Gio,self.GLib=Gio,GLib
        address=address or os.environ.get('DBUS_SESSION_BUS_ADDRESS')
        if not address:raise PlatformError('PORTAL_UNAVAILABLE','No session D-Bus address.')
        self.context=GLib.MainContext.new()
        self.connection=Gio.DBusConnection.new_for_address_sync(address,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT|Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,None,None)
        self.session=None;self.closed=False;self.subscription=None;self.pending=None
        self.devices=0;self.streams=[];self.remote=False
    def pump(self):
        for _ in range(32):
            if not self.context.pending():break
            self.context.iteration(False)
    def call(self, interface, method, signature, args, path=PATH, timeout=3000):
        try:
            return self.connection.call_sync(BUS,path,interface,method,self.GLib.Variant(signature,args),
                None,self.Gio.DBusCallFlags.NONE,timeout,None).unpack()
        except self.GLib.Error as exc:
            raise PlatformError('PORTAL_ERROR',str(exc)) from exc
    def _close_request(self,path):
        if path:
            try:self.call(REQUEST,'Close','()',(),path=path,timeout=500)
            except PlatformError:pass
    def request(self,interface,method,signature,args,cancelled,timeout=90):
        token='r'+uuid.uuid4().hex
        options=dict(args[-1]);options['handle_token']=self.GLib.Variant('s',token)
        args=(*args[:-1],options)
        sender=self.connection.get_unique_name().lstrip(':').replace('.','_')
        expected=PATH+'/request/'+sender+'/'+token
        responses={};actual=None;complete=False
        def response(_c,_sender,path,_iface,_signal,params,*_):responses[path]=params.unpack()
        self.context.push_thread_default()
        sub=self.connection.signal_subscribe(BUS,REQUEST,'Response',None,None,
            self.Gio.DBusSignalFlags.NONE,response,None)
        try:
            if cancelled():raise PlatformError('CANCELLED','Cancelled before portal request.')
            self.pending=expected
            actual=self.call(interface,method,signature,args)[0];self.pending=actual
            end=time.monotonic()+timeout
            while True:
                self.pump()
                if cancelled():raise PlatformError('CANCELLED','Portal consent cancelled; request closed.')
                if actual in responses:
                    code,result=responses[actual];complete=True
                    if code:raise PlatformError('CONSENT_DENIED' if code==1 else 'PORTAL_FAILED','Portal request did not succeed.',{'response':code})
                    return result
                if time.monotonic()>=end:raise PlatformError('PORTAL_TIMEOUT','Portal consent timed out; request closed.')
                time.sleep(.01)
        finally:
            if not complete:self._close_request(actual or expected)
            self.pending=None;self.connection.signal_unsubscribe(sub);self.context.pop_thread_default()
    def connect(self,cancelled=lambda:False,devices=0,source_types=3,timeout=90):
        if devices not in (0,1,2,3):raise PlatformError('INVALID_ARGUMENT','Supported device mask is 0..3.')
        if self.session and not self.closed:return self.streams
        self.closed=False;self.remote=bool(devices);interface=RD if devices else SC
        V=self.GLib.Variant
        try:
            result=self.request(interface,'CreateSession','(a{sv})',({'session_handle_token':V('s','s'+uuid.uuid4().hex)},),cancelled,timeout)
            self.session=result['session_handle']
            def ended(*_):self.closed=True
            self.context.push_thread_default()
            try:self.subscription=self.connection.signal_subscribe(BUS,SESSION,'Closed',self.session,None,self.Gio.DBusSignalFlags.NONE,ended,None)
            finally:self.context.pop_thread_default()
            if devices:self.request(RD,'SelectDevices','(oa{sv})',(self.session,{'types':V('u',devices),'persist_mode':V('u',0)}),cancelled,timeout)
            self.request(SC,'SelectSources','(oa{sv})',(self.session,{'types':V('u',source_types),'multiple':V('b',False),'cursor_mode':V('u',1)}),cancelled,timeout)
            result=self.request(interface,'Start','(osa{sv})',(self.session,'',{}),cancelled,timeout)
            self.devices=int(result.get('devices',0));self.streams=result.get('streams',[])
            if devices and self.devices & devices != devices:raise PlatformError('DEVICE_DENIED','Requested remote input devices were not granted.')
            if not self.streams:raise PlatformError('NO_STREAM','Portal returned no capture stream.')
            if cancelled():raise PlatformError('CANCELLED','Cancelled after consent; session closed.')
            return self.streams
        except BaseException:
            self.close_session();raise
    def ensure(self):
        self.pump()
        if not self.session or self.closed:raise PlatformError('SESSION_CLOSED','Portal session ended; explicit connection required.')
    def pipewire_fd(self):
        self.ensure()
        try:
            result,fds=self.connection.call_with_unix_fd_list_sync(BUS,PATH,SC,'OpenPipeWireRemote',
                self.GLib.Variant('(oa{sv})',(self.session,{})),self.GLib.VariantType.new('(h)'),
                self.Gio.DBusCallFlags.NONE,3000,None,None)
            return fds.get(result.unpack()[0])
        except self.GLib.Error as exc:raise PlatformError('PIPEWIRE_UNAVAILABLE',str(exc)) from exc
    def notify(self,method,signature,args):
        self.ensure()
        if not self.remote:raise PlatformError('DEVICE_DENIED','Capture-only session has no input grant.')
        return self.call(RD,method,signature,(self.session,{},*args),timeout=1000)
    def close_session(self):
        if self.session:
            try:self.call(SESSION,'Close','()',(),path=self.session,timeout=500)
            except PlatformError:pass
        if self.subscription:self.connection.signal_unsubscribe(self.subscription)
        self.subscription=None;self.session=None;self.closed=True;self.streams=[];self.devices=0
    def close(self):
        self.close_session()
        if not self.connection.is_closed():self.connection.close_sync(None)

class _GstPipeWireReader:
    """One negotiated RGB stream; samples are real PipeWire buffers, never root crops."""
    def __init__(self,fd,node_id):
        self.fd=fd;self.pipeline=None;self.last=None
        try:
            import gi
            prepare_local_typelib()
            gi.require_version('Gst','1.0');gi.require_version('GstVideo','1.0')
            from gi.repository import Gst, GstVideo
            self.Gst,self.GstVideo=Gst,GstVideo;Gst.init(None)
            if not Gst.ElementFactory.find('pipewiresrc'):raise PlatformError('PIPEWIRE_UNAVAILABLE','GStreamer pipewiresrc plugin is unavailable.')
            self.pipeline=Gst.parse_launch(f'pipewiresrc fd={int(fd)} path={int(node_id)} do-timestamp=true always-copy=true ! video/x-raw,format={{BGRx,RGBx,BGRA,RGBA,RGB,BGR}} ! appsink name=frames max-buffers=1 drop=true sync=false')
            self.sink=self.pipeline.get_by_name('frames')
            if self.pipeline.set_state(Gst.State.PLAYING)==Gst.StateChangeReturn.FAILURE:raise PlatformError('CAPTURE_FAILED','PipeWire pipeline could not start.')
        except (ImportError,ValueError) as exc:
            self.close();raise PlatformError('DEPENDENCY_UNAVAILABLE','GStreamer/GstVideo introspection or pipeline support is missing: '+str(exc)) from exc
        except BaseException:self.close();raise
    def capture(self,cancelled=lambda:False,timeout=3):
        from PIL import Image
        end=time.monotonic()+timeout;rejected_frames=0
        while time.monotonic()<end:
            if cancelled():raise PlatformError('CANCELLED','Capture cancelled.')
            sample=self.sink.emit('try-pull-sample',50_000_000)
            if sample is not None:
                pad=self.sink.get_static_pad('sink')
                for index in range(32):
                    event=pad.get_sticky_event(self.Gst.EventType.TAG,index)
                    if event is None:break
                    found,orientation=event.parse_tag().get_string('image-orientation')
                    if found and orientation!='rotate-0':raise PlatformError('CAPTURE_ORIENTATION_UNSUPPORTED','Nontrivial stream orientation requires a qualified pixel transform.')
                info=self.GstVideo.VideoInfo.new_from_caps(sample.get_caps());buffer=sample.get_buffer()
                flags=buffer.get_flags()
                if flags & (self.Gst.BufferFlags.CORRUPTED|self.Gst.BufferFlags.GAP|self.Gst.BufferFlags.DECODE_ONLY):continue
                ok,mapped=buffer.map(self.Gst.MapFlags.READ)
                if not ok:raise PlatformError('CAPTURE_FAILED','Cannot map PipeWire buffer.')
                try:
                    width,height=int(info.width),int(info.height);meta=self.GstVideo.buffer_get_video_meta(buffer)
                    stride=int(meta.stride[0] if meta else info.stride[0]);offset=int(meta.offset[0] if meta else info.offset[0])
                    formats={'BGRx':('BGRX',4),'RGBx':('RGBX',4),'BGRA':('BGRA',4),'RGBA':('RGBA',4),'RGB':('RGB',3),'BGR':('BGR',3)}
                    raw,bpp=formats[info.finfo.name]
                    if width<=0 or height<=0 or width*height>40_000_000 or stride<width*bpp or offset<0:raise PlatformError('PIXEL_FORMAT','Invalid or excessive negotiated frame geometry.')
                    mode='RGBA' if raw in ('RGBA','BGRA') else 'RGB'
                    data=bytes(mapped.data)[offset:]
                    if len(data)<stride*(height-1)+width*bpp:
                        # Some PipeWire 1.0.x producers initially expose empty
                        # negotiated buffers. Never turn these into black pixels.
                        rejected_frames+=1
                        continue
                    image=Image.frombytes(mode,(width,height),data,'raw',raw,stride,1).convert('RGB')
                    frame={'width':width,'height':height,'pts':int(buffer.pts),'format':info.finfo.name,'stride':stride,'buffer_flags':int(flags),'rejected_incomplete_frames':rejected_frames,'received_at':time.time(),'cached':False}
                    self.last=(image.copy(),frame)
                    return image,frame
                finally:buffer.unmap(mapped)
            message=self.pipeline.get_bus().pop_filtered(self.Gst.MessageType.ERROR|self.Gst.MessageType.EOS)
            if message:raise PlatformError('CAPTURE_FAILED','PipeWire stream stopped or failed.')
            # ScreenCast is damage-driven: unchanged surfaces need not emit a
            # new frame. Preserve the real frame receipt time instead of
            # manufacturing a new capture timestamp for a cached image.
            if self.last:
                image,frame=self.last
                return image.copy(),dict(frame,cached=True)
        raise PlatformError('CAPTURE_TIMEOUT','No fresh PipeWire frame within capture budget.')
    def close(self):
        if self.pipeline is not None:self.pipeline.set_state(self.Gst.State.NULL);self.pipeline=None
        if getattr(self,'fd',None) is not None:os.close(self.fd);self.fd=None

class GnomeAuthority:
    """Optional read-only bridge, authenticated as the actual GNOME Shell owner.

    The upstream computer-use-linux bridge supplies useful window/layout data,
    but lacks input state. This stricter companion adds one atomic Snapshot.
    """
    SERVICE='org.opencode.DesktopAuthority'
    PATH='/org/opencode/DesktopAuthority'
    def __init__(self,portal):
        self.portal=portal;self.connection=portal.connection;self.Gio=portal.Gio;self.GLib=portal.GLib
        self.owner=None;self.generation=None
        self.snapshot()
    def _call(self,bus,path,interface,method,signature,args):
        try:return self.connection.call_sync(bus,path,interface,method,self.GLib.Variant(signature,args),None,self.Gio.DBusCallFlags.NONE,1000,None).unpack()
        except self.GLib.Error as exc:raise PlatformError('AUTHORITY_UNAVAILABLE','GNOME read-only authority is unavailable: '+str(exc)) from exc
    @staticmethod
    def _held_state(nodes,complete):
        """Only ioctl current key/button bits; never read events or change ACLs."""
        import fcntl,hashlib,json,re,stat
        if not complete or not isinstance(nodes,list) or len(nodes)>64 or not all(isinstance(n,str) for n in nodes):
            return {'known':False,'reason':'Physical device inventory is incomplete.'}
        held=False;identities=[]
        for node in sorted(set(nodes)):
            if not isinstance(node,str) or not re.fullmatch(r'/dev/input/event[0-9]+',node):
                return {'known':False,'reason':'Invalid physical device path.'}
            fd=None
            try:
                fd=os.open(node,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW|os.O_CLOEXEC)
                st=os.fstat(fd)
                if not stat.S_ISCHR(st.st_mode) or os.major(st.st_rdev)!=13:
                    return {'known':False,'reason':'Physical device is not a Linux input character device.'}
                bits=bytearray(96) # KEY_MAX 0x2ff, includes pointer buttons.
                fcntl.ioctl(fd,0x80000000|(len(bits)<<16)|(ord('E')<<8)|0x18,bits,True)
                held=held or any(bits);identities.append((node,st.st_dev,st.st_ino,st.st_rdev))
            except OSError as exc:
                return {'known':False,'reason':f'Existing read permission or EVIOCGKEY unavailable for {node}: errno {exc.errno}. No permission changes made.'}
            finally:
                if fd is not None:os.close(fd)
        return {'known':True,'held':held,'device_fingerprint':hashlib.sha256(json.dumps(identities).encode()).hexdigest()}
    def snapshot(self):
        import json
        def dbus(method,args):return self._call('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus',method,'(s)',args)[0]
        owner=dbus('GetNameOwner',(self.SERVICE,));shell=dbus('GetNameOwner',('org.gnome.Shell',))
        uid=dbus('GetConnectionUnixUser',(owner,))
        if owner!=shell or uid!=os.getuid():raise PlatformError('AUTHORITY_UNTRUSTED','Authority is not owned by this user’s GNOME Shell connection.')
        if self.owner and owner!=self.owner:raise PlatformError('SESSION_CLOSED','GNOME Shell owner changed; reconnect required.')
        result=json.loads(self._call(owner,self.PATH,self.SERVICE,'Snapshot','()',())[0])
        if result.get('version')!=1 or not result.get('generation'):raise PlatformError('AUTHORITY_UNAVAILABLE','Unsupported authority contract.')
        if self.generation and result['generation']!=self.generation:raise PlatformError('SESSION_CLOSED','Authority generation changed; reconnect required.')
        input_state=self._held_state(result.get('input_devices'),result.get('input_devices_complete',False))
        interaction=result['interaction'];interaction['held_input_known']=input_state['known']
        interaction['input_state_reason']=input_state.get('reason')
        interaction['input_device_fingerprint']=input_state.get('device_fingerprint')
        interaction['physical_held_input']=input_state.get('held') if input_state['known'] else None
        if input_state['known']:interaction['held_input']=bool(interaction.get('held_input') or input_state['held'])
        self.owner=owner;self.generation=result['generation'];return result
    def windows(self):
        state=self.snapshot();result=[]
        for row in state['windows']:
            if not row.get('pid') or not row.get('bounds'):continue
            key=f"gnome:{state['generation']}:{int(row['native_id'])}:{int(row['pid'])}"
            result.append(dict(row,window_id=key,backend='wayland-gnome-portal',pixel_bounds=row['bounds'],origin='window-frame',mapped=not row.get('hidden'),states=[]))
        return result
    def resolve(self,meta):
        rows=self.windows()
        if meta.get('window_id','').startswith('gnome:'):rows=[r for r in rows if r['window_id']==meta['window_id']]
        else:rows=[r for r in rows if r['pid']==meta.get('pid') and r['title']==meta.get('title')]
        if len(rows)!=1:raise PlatformError('AMBIGUOUS_WINDOW','GNOME authority requires one exact live window.')
        row=rows[0]
        if meta.get('observed_gnome_id',row['native_id'])!=row['native_id']:raise PlatformError('STALE_WINDOW','GNOME window was replaced.')
        return row
    def interaction_state(self):return self.snapshot()['interaction']
    def check(self,meta,cancelled=lambda:False,baseline=None,own_held=False):
        if cancelled():raise PlatformError('CANCELLED','No further portal input sent.')
        row=self.resolve(meta);state=self.snapshot()['interaction']
        if not state.get('available') or state.get('active')!=row['native_id']:raise PlatformError('FOCUS_LOST','GNOME target lost focus or a shell modal/overview is active.')
        if not state.get('held_input_known'):raise PlatformError('INPUT_STATE_UNKNOWN',state.get('input_state_reason') or 'Physical input state is unavailable; existing read access to every exact compositor device is required.')
        if state.get('physical_held_input'):raise PlatformError('USER_INPUT_ACTIVE','A physical user key or button is held; task-owned modifiers do not waive this guard.')
        if state.get('held_input') and not own_held:raise PlatformError('USER_INPUT_ACTIVE','A user input is held.')
        if baseline is not None and state.get('input_epoch')!=baseline.get('input_epoch'):raise PlatformError('USER_INPUT_ACTIVE','Physical user input occurred; remaining input stopped.')
        if baseline is not None and state.get('input_device_fingerprint')!=baseline.get('input_device_fingerprint'):raise PlatformError('USER_INPUT_ACTIVE','Physical device inventory changed; remaining input stopped.')
        if cancelled():raise PlatformError('CANCELLED','Cancelled during authority validation; no further portal input sent.')
        return row,state

class PipeWireReader:
    """Own capture subprocess: a blocked native plugin cannot defeat cancellation."""
    MAX_REPLY_BYTES=64*1024*1024
    def __init__(self,fd,node_id):
        import subprocess,sys
        self.buffer=b'';self.p=None
        try:
            self.p=subprocess.Popen([sys.executable,'-B',os.path.abspath(__file__),'--pipewire-reader',str(fd),str(node_id)],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,pass_fds=(fd,))
            result=self._read(lambda:False,4)
            if not result.get('ready'):raise PlatformError(result.get('code','CAPTURE_FAILED'),result.get('error','Capture worker failed.'))
        except BaseException:self.close();raise
        finally:os.close(fd)
    def _read(self,cancelled,timeout):
        import json,selectors
        end=time.monotonic()+timeout
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(self.p.stdout,selectors.EVENT_READ)
                while b'\n' not in self.buffer:
                    if cancelled():raise PlatformError('CANCELLED','Capture cancelled; owned stream worker stopped.')
                    if time.monotonic()>=end:raise PlatformError('CAPTURE_TIMEOUT','Native capture worker exceeded its time budget and was stopped.')
                    if sel.select(.02):
                        chunk=os.read(self.p.stdout.fileno(),65536)
                        if not chunk:raise PlatformError('CAPTURE_FAILED','Capture worker exited before delivering a frame.')
                        self.buffer+=chunk
                        if len(self.buffer)>self.MAX_REPLY_BYTES:raise PlatformError('IMAGE_TOO_LARGE','Capture worker frame exceeds bounded transport size.')
            line,self.buffer=self.buffer.split(b'\n',1)
            try:result=json.loads(line)
            except (ValueError,UnicodeDecodeError) as exc:raise PlatformError('CAPTURE_FAILED','Invalid capture worker reply.') from exc
            if not isinstance(result,dict):raise PlatformError('CAPTURE_FAILED','Capture worker reply must be an object.')
            return result
        except BaseException:self.close();raise
    def capture(self,cancelled=lambda:False,timeout=3):
        import base64,io
        from PIL import Image
        if cancelled():raise PlatformError('CANCELLED','Capture cancelled.')
        if not self.p or self.p.poll() is not None:raise PlatformError('SESSION_CLOSED','Capture stream worker ended; reconnect required.')
        self.p.stdin.write(b'capture\n');self.p.stdin.flush()
        result=self._read(cancelled,timeout+.5)
        if 'error' in result:raise PlatformError(result.get('code','CAPTURE_FAILED'),result['error'])
        try:
            if not isinstance(result.get('frame'),dict):raise ValueError('Missing frame metadata')
            image=Image.open(io.BytesIO(base64.b64decode(result['png'],validate=True))).convert('RGB')
            return image,result['frame']
        except Exception as exc:
            self.close();raise PlatformError('CAPTURE_FAILED','Invalid image from capture worker; stream closed.') from exc
    def close(self):
        import subprocess
        self.buffer=b''
        if self.p and self.p.poll() is None:
            try:self.p.stdin.close();self.p.wait(timeout=.1)
            except (BrokenPipeError,subprocess.TimeoutExpired):
                self.p.terminate()
                try:self.p.wait(timeout=.3)
                except subprocess.TimeoutExpired:self.p.kill();self.p.wait(timeout=.3)

if __name__=='__main__':
    import base64,io,json,sys
    if len(sys.argv)!=4 or sys.argv[1]!='--pipewire-reader':raise SystemExit(2)
    reader=None
    try:
        reader=_GstPipeWireReader(int(sys.argv[2]),int(sys.argv[3]));print(json.dumps({'ready':True}),flush=True)
        for line in sys.stdin:
            if line.strip()!='capture':break
            try:
                im,frame=reader.capture();buf=io.BytesIO();im.save(buf,format='PNG')
                print(json.dumps({'frame':frame,'png':base64.b64encode(buf.getvalue()).decode('ascii')}),flush=True)
            except Exception as exc:print(json.dumps({'error':str(exc),'code':getattr(exc,'code','CAPTURE_FAILED')}),flush=True)
    except Exception as exc:print(json.dumps({'error':str(exc),'code':getattr(exc,'code','CAPTURE_FAILED')}),flush=True)
    finally:
        if reader:reader.close()
