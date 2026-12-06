/* Read-only GNOME 46 bridge. No Eval, activation, key injection or policy edits. */
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Clutter from 'gi://Clutter';
import Meta from 'gi://Meta';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
const SERVICE='org.opencode.DesktopAuthority';
const XML=`<node><interface name="${SERVICE}"><method name="Snapshot"><arg type="s" name="state" direction="out"/></method></interface></node>`;
export default class DesktopAuthority extends Extension {
    enable() {
        this.generation=GLib.uuid_string_random();this.inputEpoch=0;this.keys=new Set();
        // Startup is not proof that no key was held across login. The client
        // independently queries EVIOCGKEY using existing read permissions.
        this.inputStateKnown=false;
        this.unknownPhysicalDevice=false;
        this.signal=global.stage.connect('captured-event',(_stage,event)=>{
            const device=event.get_source_device?.();
            const node=device?.get_device_node?.();
            if (node?.startsWith('/dev/input/')) {
                this.inputEpoch++;
                if(event.type()===Clutter.EventType.KEY_PRESS)this.keys.add(event.get_key_code());
                if(event.type()===Clutter.EventType.KEY_RELEASE)this.keys.delete(event.get_key_code());
            } else if (device && typeof device.get_device_node!=='function') {
                this.unknownPhysicalDevice=true;
            }
            return Clutter.EVENT_PROPAGATE;
        });
        this.object=Gio.DBusExportedObject.wrapJSObject(XML,this);
        this.object.export(Gio.DBus.session,'/org/opencode/DesktopAuthority');
        this.owner=Gio.DBus.session.own_name(SERVICE,Gio.BusNameOwnerFlags.NONE,null,null);
    }
    SnapshotAsync(_args,invocation) {
        try {
            const [uid]=Gio.DBus.session.call_sync('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus','GetConnectionUnixUser',new GLib.Variant('(s)',[invocation.get_sender()]),new GLib.VariantType('(u)'),Gio.DBusCallFlags.NONE,1000,null).deep_unpack();
            if(uid!==this._uid())throw new Error('Caller UID differs');
            const [x,y,mask]=global.get_pointer();
            const windows=global.get_window_actors().map(a=>a.meta_window).filter(w=>w && !w.is_override_redirect?.() && w.get_window_type?.()!==Meta.WindowType.DESKTOP);
            const focused=global.display.focus_window;
            let actor=global.stage.get_actor_at_pos(Clutter.PickMode.REACTIVE,x,y),pointerWindow=null;
            while(actor){if(actor.meta_window){pointerWindow=actor.meta_window;break;}actor=actor.get_parent?.();}
            const blocked=Main.overview.visible || Main.sessionMode.isLocked || (Main.modalCount??0)>0;
            const seat=Clutter.get_default_backend().get_default_seat();
            const devices=seat.list_devices();
            const inputNodes=devices.map(d=>d.get_device_node?.()??null);
            const devicesComplete=inputNodes.every(n=>typeof n==='string'&&/^\/dev\/input\/event[0-9]+$/.test(n));
            const state={version:1,generation:this.generation,input_epoch:this.inputEpoch,
                monotonic_us:GLib.get_monotonic_time(),
                input_devices:[...new Set(inputNodes.filter(n=>n!==null))],input_devices_complete:devicesComplete&&!this.unknownPhysicalDevice,
                interaction:{available:!blocked,active:focused?Number(focused.get_id()):null,
                    pointer:{x,y},pointer_window_id:pointerWindow?Number(pointerWindow.get_id()):null,
                    held_input:!!(mask & (Clutter.ModifierType.SHIFT_MASK|Clutter.ModifierType.CONTROL_MASK|Clutter.ModifierType.MOD1_MASK|Clutter.ModifierType.SUPER_MASK|Clutter.ModifierType.BUTTON1_MASK|Clutter.ModifierType.BUTTON2_MASK|Clutter.ModifierType.BUTTON3_MASK|Clutter.ModifierType.BUTTON4_MASK|Clutter.ModifierType.BUTTON5_MASK)) || this.keys.size>0,
                    held_input_known:this.inputStateKnown && !this.unknownPhysicalDevice,
                    blocked:!!blocked,input_epoch:this.inputEpoch},
                monitors:Main.layoutManager.monitors.map(m=>({x:m.x,y:m.y,width:m.width,height:m.height,scale:m.geometry_scale??1,index:m.index})),
                windows:windows.map(w=>({native_id:Number(w.get_id()),pid:w.get_pid(),title:w.get_title()??'',bounds:(()=>{const b=w.get_frame_rect();return {x:b.x,y:b.y,width:b.width,height:b.height};})(),hidden:w.minimized,active:w===focused&&!blocked}))};
            invocation.return_value(new GLib.Variant('(s)',[JSON.stringify(state)]));
        } catch(e) {invocation.return_dbus_error(SERVICE+'.Unavailable',String(e));}
    }
    _uid() {
        const [uid]=Gio.DBus.session.call_sync('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus','GetConnectionUnixUser',new GLib.Variant('(s)',[Gio.DBus.session.get_unique_name()]),new GLib.VariantType('(u)'),Gio.DBusCallFlags.NONE,1000,null).deep_unpack();
        return uid;
    }
    disable() {
        if(this.signal)global.stage.disconnect(this.signal);
        if(this.owner)Gio.DBus.session.unown_name(this.owner);
        this.object?.unexport();this.object=null;this.keys?.clear();
    }
}
