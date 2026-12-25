#!/usr/bin/python3
"""Exercise this release's public screenshot/click protocol on private native displays. No model is required."""
import argparse
import base64
import hashlib
import io
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
PROFILES = [(960, 640, 96, 1, "windowed"), (1366, 768, 120, 1, "maximized"), (2560, 1440, 144, 2, "fullscreen")]
FIXTURE = "publish_pointer_canary_fixture.py"


def require(value, message):
    if not value:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def identity(root):
    manifest = root / "manifest.json"
    names = ("server.py", Path(__file__).name, FIXTURE)
    if manifest.exists():
        raw = manifest.read_bytes()
        data = json.loads(raw)
        sources = data["sources"]
        require(data["schema"] == "opencode.visual-sandbox/v1" and all(n in sources for n in names),
                "candidate manifest does not declare the server, canary and native receiver")
        for name, digest in sources.items():
            path = root / name
            require(path.is_relative_to(root) and ".." not in Path(name).parts and path.resolve().is_relative_to(root)
                    and sha(path.read_bytes()) == digest, "manifest mismatch for " + name)
        return {"kind": "release", "release": root.name, "sourceCommit": data["sourceCommit"],
                "sourceDigest": data["sourceDigest"], "manifestSha256": sha(raw), "verifiedSourceFiles": len(sources)}
    if not (root/".git").exists():
        hashes={p.name:sha(p.read_bytes()) for p in sorted(root.glob("*.py"))}
        return {"kind":"source-copy","sourceCommit":None,"sourceDigest":sha(json.dumps(hashes,sort_keys=True).encode()),
                "verifiedSourceFiles":len(hashes)}
    head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"], text=True)
    return {"kind": "checkout", "sourceCommit": head, "dirty": bool(dirty), "sha256": {n:sha((root/n).read_bytes()) for n in names}}


class Client:
    """One private stdio MCP process; one outstanding ordinary public tools/call at a time."""
    def __init__(self, env, log, side):
        self.side, self.request_id, self.messages = side, 0, queue.Queue()
        self.nonce = env["OPENCODE_POINTER_CANARY_NONCE"]
        self.process = subprocess.Popen([sys.executable, "-B", str(HERE/"server.py")], cwd=HERE,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, env=env, text=True)
        def reader():
            try:
                for line in self.process.stdout:
                    self.messages.put(json.loads(line))
            finally:
                self.messages.put(None)
        threading.Thread(target=reader, daemon=True).start()

    def send(self, msg):
        self.process.stdin.write(json.dumps({"jsonrpc":"2.0", **msg})+"\n")
        self.process.stdin.flush()

    def request(self, method, params):
        self.request_id += 1
        self.send({"id": self.request_id, "method": method, "params": params})
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            msg = self.messages.get(timeout=max(.01, deadline-time.monotonic()))
            require(msg, "MCP server stopped")
            if msg.get("id") == self.request_id and "result" in msg:
                return msg["result"]
            if msg.get("method") == "ping":
                self.send({"id": msg["id"], "result": {}})
            else:
                require("method" not in msg or "id" not in msg, "unexpected interactive MCP request")
        raise RuntimeError("MCP request timed out")

    def call(self, name, args):
        meta = {"ai.opencode/sessionID":"ses_private_pointer_canary_"+self.nonce,
                "ai.opencode/vision":{"maxSide":self.side, "maxPixels":self.side*self.side}}
        result = self.request("tools/call", {"name":name,"arguments":args,"_meta":meta})
        return json.loads(result["content"][0]["text"]), result

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(3)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(3)


def wait_for(check, seconds=2):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(.02)
    return False


def snapshot(client, sid, **args):
    from PIL import Image
    note, result = client.call("sandbox_screenshot", {"sandbox_id":sid,"grid":False,"details":False,**args})
    require("image" in note, "public screenshot failed: "+str(note.get("error")))
    view = note["image"]
    candidates = []
    for part in result["content"]:
        if part.get("type") == "image":
            raw = base64.b64decode(part["data"], validate=True)
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            if image.size == (view["width"],view["height"]):
                candidates.append((image, sha(raw)))
    require(len(candidates) == 1, "could not uniquely bind the PNG to its public view_id")
    return view, *candidates[0]


def checked_crop(client, sid, parent, region, scale):
    """Independently derive the floor/ceiling bounds of the requested rectangle in its parent PNG."""
    view,pic,_=parent
    crop=snapshot(client,sid,view_id=view["view_id"],region=region,scale=scale)
    expected={}
    for i,(axis,size) in enumerate((("x","width"),("y","height"))):
        origin,extent=view["region"][axis],view["region"][size]
        left=max(0,region[axis]*extent//pic.size[i])
        end_n=(region[axis]+region[size])*extent
        right=min(extent,-(-end_n//pic.size[i]))
        expected.update({axis:origin+left,size:right-left})
    require(expected==crop[0]["region"],"nested crop source origin or extent differs from its parent PNG")
    return crop


def locate(image, color):
    from PIL import ImageChops
    from publish_pointer_canary_fixture import COLORS
    mask = None
    for channel, value in zip(image.split(), COLORS[color]):
        component = channel.point([255 if abs(i-value)<=39 else 0 for i in range(256)])
        mask = component if mask is None else ImageChops.multiply(mask, component)
    bounds = mask.getbbox()
    require(bounds, color+" target absent from displayed PNG")
    l,t,r,b=bounds
    center=[(l+r-1)//2,(t+b-1)//2]
    require(mask.getpixel(tuple(center))!=0,"displayed marker is ambiguous: "+color)
    return center,list(bounds)


def verify_display(client, sid, view, report):
    """Read only the public synthetic acuity PNG. Its score belongs to this disposable machine-observer session."""
    from PIL import Image, ImageOps
    note,result=client.call("sandbox_vision_check",{"sandbox_id":sid,"view_id":view["view_id"]})
    picture=next(p for p in result["content"] if p.get("type")=="image")
    raw=base64.b64decode(picture["data"],validate=True)
    image=Image.open(io.BytesIO(raw)).convert("L")
    # The chart labels its rows A..G in the left column. Read the separate digit column with the system OCR.
    # No server state, code strings, character guesses or per-group verification feedback are consulted.
    width=next(x for x in range(35,min(180,image.width)) if image.getpixel((x,1))<50)
    patches=[]
    y=4
    for rung in note["ladder_picture_px"][:5]:
        line=max(rung,11)
        group=image.crop((23,y,width-1,y+line+5))
        group=ImageOps.autocontrast(group).resize((group.width*5,group.height*5),Image.Resampling.LANCZOS)
        patches.append(group)
        y+=line+6
    reads={}
    for i,patch in enumerate(patches):
        buf=io.BytesIO()
        ImageOps.expand(patch,16,255).save(buf,format="PNG")
        cmd=["tesseract","stdin","stdout","--psm","7","-l","eng","-c","tessedit_char_whitelist=0123456789"]
        reply=subprocess.run(cmd,input=buf.getvalue(),capture_output=True,timeout=4)
        digits=reply.stdout.decode().strip()
        if re.fullmatch("[0-9]{4}",digits):
            reads[chr(65+i)]=digits
        else:
            break
    verified,_=client.call("sandbox_vision_verify",{"sandbox_id":sid,"probe":note["probe"],"readings":" ".join(k+"="+v for k,v in reads.items())})
    report.setdefault("acuity",[]).append({"observer":"private synthetic OCR","view":view["view_id"],
        "pngSha256":sha(raw),"rungsRead":len(reads),"sourcePx":verified.get("acuity_source_px")})


def app_events(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.endswith("}")] if path.exists() else []


def test_point(client, sid, root, recorder, report, target, observed, stale=False, allow_acuity_refusal=False, fit=False, split="check"):
    view, image, digest = observed
    point, visible = locate(image, target)
    region = view["region"]
    # The center of the chosen returned pixel in its source rectangle. Integer arithmetic avoids roundoff.
    expected = [region[axis] + (2*coord+1)*region[length]//(2*extent) for axis,coord,length,extent in
                zip(("x","y"),point,("width","height"),image.size)]
    sample = {"target":target, "stale":stale, "view_id":view["view_id"], "pngSha256":digest,
              "pngSize":list(image.size), "sourceRegion":region, "displayed":point, "displayedBounds":visible,
              "expectedRoot":expected, "physical":[], "application":[]}
    report["points"].append(sample)
    sample["split"]=split
    sample["nativeMarker"]=recorder.native_marker(target,expected)
    if not stale:
        require(sample["nativeMarker"].get("atExpected"),"raw screen marker differs from returned image or its coordinate map")
    sample["focusBefore"]=recorder.focus()
    motion_before=len(recorder.motions)
    physical_before = len(recorder.events)
    app_before = len(app_events(root/"events"))
    note,_ = client.call("sandbox_click", {"sandbox_id":sid,"view_id":view["view_id"],"x":point[0],"y":point[1],
                                          "button":"left","count":1,"grid":False,"screenshot":False})
    receipt=note.get("action_receipt") or {key:note[key] for key in
              ("phase","input_dispatched","button_dispatched","pointer_dispatch","intended","readbacks") if key in note}
    clicked = note.get("clicked") or {}
    dispatch = [clicked.get("x"),clicked.get("y")] if "x" in clicked else None
    device=clicked.get("pointer_dispatch") or receipt.get("pointer_dispatch") or note.get("pointer_dispatch") or {}
    proposed=device.get("expected_root",dispatch)
    sample.update(dispatched=dispatch, proposedRoot=proposed, pointerDispatch=device,
                  receipt=receipt, error=note.get("error"), status=note.get("status"))
    unreadable=note.get("error") in ("VISION_CHECK_NEEDED","VIEW_NOT_CLEAR_ENOUGH")
    landing_refused=note.get("error")=="POINTER_NOT_AT_TARGET"
    if stale or unreadable or landing_refused:
        time.sleep(.15)
    else:
        wait_for(lambda:len(recorder.events)>=physical_before+2 and len(app_events(root/"events"))>=app_before+2)
    sample["focusAfter"]=recorder.focus()
    sample["pointerAfter"]=recorder.pointer()
    sample["motions"]=recorder.motions[motion_before:]
    sample["physical"] = recorder.events[physical_before:]
    sample["application"] = app_events(root/"events")[app_before:]
    sample["actualRoot"] = [e["root"] for e in sample["physical"]]
    sample["appTarget"] = [e["target"] for e in sample["application"]]
    if not stale:
        require(sample["nativeMarker"].get("atExpected"),"raw screen marker differs from returned image or its coordinate map")
        require(sample["focusAfter"]==sample["focusBefore"],"native focus changed across the intended input")
    if proposed is not None:
        sample["imageMappingError"]=[a-b for a,b in zip(proposed,expected)]
    if device.get("command"):
        sample["backendResponse"]=[a-b for a,b in zip(sample["pointerAfter"]["root"],device["command"])]
    if fit and landing_refused:
        require(receipt.get("button_dispatched") is False and device.get("backend")=="xdotool.absolute" and
                proposed==expected and len(device.get("command",[]))==2 and not device.get("correction_applied"),
                "cannot attribute this refusal solely to the absolute backend")
        require(not sample["physical"] and not sample["application"] and not (sample["pointerAfter"]["mask"] & 0x1f00)
                and sample["motions"] and sample["motions"][-1]["root"]==sample["pointerAfter"]["root"],
                "calibration requires matching raw motion and pointer readback without any application or button effect")
        sample["verdict"]="backend_displacement_before_press"
        return sample["verdict"]
    if allow_acuity_refusal and unreadable:
        require(not sample["physical"] and not sample["application"] and dispatch is None and
                receipt.get("input_dispatched") in (None,False), "visual refusal had an unconfirmed or real input")
        sample["verdict"]="visual_refusal_without_input"
        sample["message"]=note.get("message")
        return sample["verdict"]
    if stale:
        require(receipt.get("input_dispatched") is False and not sample["physical"] and not sample["application"],
                "stale view caused input or did not explicitly refuse dispatch")
        sample["verdict"]="refused_without_input"
        return
    require(receipt.get("input_dispatched") is True, "valid view refused: "+str(sample["error"]))
    require(proposed==expected, "public proposed root differs from the displayed pixel center")
    require([(e["event"],e["button"]) for e in sample["physical"]]==[("press",1),("release",1)],
            "missing or extra native button event")
    require(sample["actualRoot"] == [expected,expected], "native X/Y differs from the requested view transform")
    require([(e["event"],e["target"]) for e in sample["application"]]==[("press",target),("release",target)],
            "wrong application target, focus or extra side effect")
    actual_bounds=sample["application"][0]["widget_root"]
    center=[actual_bounds[i]+(actual_bounds[i+2]-1)/2 for i in range(2)]
    errors=[expected[i]-center[i] for i in range(2)]
    # Finite displayed and native pixels each have a half-pixel uncertainty.
    tolerance=[math.ceil(region[dim]/image.size[i]/2+.5) for i,dim in enumerate(("width","height"))]
    sample.update(nativeTargetCenter=center,centerError=errors,centerTolerance=tolerance)
    require(all(abs(e)<=t for e,t in zip(errors,tolerance)), "native pointer missed the displayed target center")
    sample["verdict"]="hit"


def observed_anchor(client, sid, target):
    full=snapshot(client,sid)
    point,_=locate(full[1],target)
    region={"x":point[0]-18,"y":point[1]-14,"width":37,"height":29}
    return checked_crop(client,sid,full,region,1.63)


def calibrate_backend(client, sid, root, recorder, case):
    """Fit disposable receiver-only deflections. Revalidation clicks a new anchor excluded from the fit."""
    from coordinate_mapping import fit_axis_aligned
    first=case["points"][-1]
    evidence={"status":"unverified","backend":"xdotool.absolute","fit_anchors":[],"validation_anchors":[]}
    case["calibration"]=evidence
    training=[first]
    for target in ("blue","pink"):
        verdict=test_point(client,sid,root,recorder,case,target,observed_anchor(client,sid,target),fit=True,split="fit")
        require(verdict=="backend_displacement_before_press","displacement did not repeat on an independent anchor")
        training.append(case["points"][-1])
    for row in training:
        evidence["fit_anchors"].append({"command":row["pointerDispatch"]["command"],
            "observed":row["pointerAfter"]["root"],"expected":row["expectedRoot"],"nativeMarker":row["nativeMarker"],
            "rawMotion":row["motions"][-1],"appEvents":len(row["application"]),"buttonEvents":len(row["physical"])})
    transform=fit_axis_aligned(evidence["fit_anchors"])
    require(transform is not None,"three native observations do not support an axis-aligned inverse correction")
    evidence["transform"]=transform
    trial=root/("pointer-trial-"+client.nonce+".json")
    temporary=trial.with_suffix(".tmp")
    temporary.write_text(json.dumps(transform))
    temporary.chmod(0o600)
    temporary.replace(trial)
    try:
        (root/"move").write_text("target")
        require(wait_for(lambda:(root/"ready-1").exists()),"held-out anchor did not move")
        g=json.loads((root/"ready-1").read_text())
        require(g["window_root"]==case["geometry"]["window_root"],"window geometry changed before validation")
        test_point(client,sid,root,recorder,case,"pink",observed_anchor(client,sid,"pink"),split="holdout")
        last=case["points"][-1]
        require(last.get("verdict")=="hit" and last["pointerDispatch"].get("correction_applied") is True
                and all(last["expectedRoot"]!=row["expectedRoot"] for row in training),"inverse was not exercised on a new physical target")
        evidence["validation_anchors"].append({"command":last["pointerDispatch"]["command"],
            "observed":last["actualRoot"][0],"expected":last["expectedRoot"],"nativeMarker":last["nativeMarker"],
            "appTarget":last["appTarget"],"buttonEvents":last["physical"],"view_id":last["view_id"]})
        evidence["status"]="verified"
    finally:
        trial.unlink(missing_ok=True)


def run_screen(client, config, case, work):
    from publish_pointer_canary_fixture import PhysicalButtons
    root = work / ("screen-"+str(len(list(work.glob("screen-*")))))
    root.mkdir(mode=0o700)
    opened,_ = client.call("sandbox_open", {"gui":True,"profile":"isolated","width":config["width"],"height":config["height"],
                 "command":[sys.executable,"-B",str(HERE/Path(__file__).name),"--receiver",str(root),json.dumps(config),client.nonce],
                 "cwd":str(root),"startup_seconds":1})
    if "sandbox_id" not in opened:
        diagnostic = (root/"receiver-error").read_text() if (root/"receiver-error").exists() else opened.get("message", "")
        raise RuntimeError("private screen failed: "+str(opened.get("error"))+" "+diagnostic[-500:])
    sid = opened["sandbox_id"]
    recorder = None
    try:
        executables=set()
        native_executable=None
        for native in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                cmd=native.read_bytes().split(b"\0")
                if opened["display"].encode() in cmd:
                    name=(native.parent/"exe").resolve().name
                    if name in ("Xephyr","Xvfb"):
                        executable=(native.parent/"exe").resolve()
                        native_executable={"name":name,"sha256":sha(executable.read_bytes())}
                        executables.add(name.lower())
            except (OSError,RuntimeError):
                continue
        case["observedBackend"]=sorted(executables)
        case["backendExecutable"]=native_executable
        case["xdotoolSha256"]=sha(Path("/usr/bin/xdotool").read_bytes())
        require(executables=={config["backend"]},"private X process does not match requested backend")
        require(wait_for(lambda:(root/"ready-0").exists(),5), "GTK receiver did not draw")
        g = json.loads((root/"ready-0").read_text())
        g["coreSetupDpi"] = [25.4*px/mm for px,mm in zip(g["screen"],g["mm"])]
        # Core X setup records can retain the launch-time size. Query the current RandR monitor.
        monitor=next((m for line in g["monitors"] if (m:=re.search(r"(\d+)/(\d+)x(\d+)/(\d+)\+0\+0",line))),None)
        require(monitor, "private RandR monitor geometry unavailable")
        mw,mmw,mh,mmh=map(int,monitor.groups())
        require([mw,mh]==g["screen"] and min(mmw,mmh)>0,"unexpected private RandR topology")
        actual_dpi=[25.4*mw/mmw,25.4*mh/mmh]
        g["randrDpi"] = actual_dpi
        g["actualDpi"] = g["coreSetupDpi"]
        case["geometry"] = g
        require(g["screen"]==[config["width"],config["height"]] and g["gtk_scale"]==config["gtk_scale"], "screen or actual GTK scale differs")
        require(max(abs(v-config["dpi"]) for v in g["actualDpi"])<3,"X server did not apply requested physical DPI")
        if config["layout"] in ("fullscreen", "maximized"):
            require(g[config["layout"]], "requested native window state was not reached")
        recorder = PhysicalButtons(opened["display"])
        full = snapshot(client,sid)
        case["displayDownscaled"] = full[1].size != tuple(g["screen"])
        require(config["max_side"] >= max(g["screen"]) or case["displayDownscaled"], "requested display shrink missing")
        if case["displayDownscaled"]:
            verify_display(client,sid,full[0],case)
        first=test_point(client,sid,root,recorder,case,"green",full,allow_acuity_refusal=True,fit=True,split="fit")
        if first=="visual_refusal_without_input":
            # A fresh public challenge is permitted once and only after an independently observed zero input.
            case["acuityRechecks"]=1
            verify_display(client,sid,full[0],case)
            first=test_point(client,sid,root,recorder,case,"green",full,fit=True,split="fit")
        if first=="backend_displacement_before_press":
            calibrate_backend(client,sid,root,recorder,case)
            completed=recorder
            completed.close()
            recorder=None
            case["buttonEvents"]=list(completed.events)
            case["extraSideEffects"]=sum(e["target"]!="pink" for e in app_events(root/"events"))
            require(len(case["buttonEvents"])==len(app_events(root/"events"))==2 and not case["extraSideEffects"],
                    "extra calibration effects or incomplete held-out click")
            case["geometryFingerprint"]=sha(json.dumps([config["backend"],g],sort_keys=True).encode())
            case["status"]="PASS"
            return
        second = snapshot(client,sid)
        center,_ = locate(second[1],"pink")
        crop = {"x":center[0]-30,"y":center[1]-22,"width":61,"height":45}
        require(min(crop["x"],crop["y"])>0,"crop did not have a nonzero origin")
        close = checked_crop(client,sid,second,crop,1.37)
        ratio=close[0]["region"]["width"]/close[1].width
        require(ratio<1 and not ratio.is_integer(),"fractional crop scale was not exercised")
        center,_=locate(close[1],"pink")
        subregion={"x":center[0]-22,"y":center[1]-16,"width":45,"height":33}
        nested=checked_crop(client,sid,close,subregion,2.31)
        case["requestedCrops"]=[crop,subregion]
        case["nestedCrop"]=[{"view_id":v["view_id"],"sourceRegion":v["region"],"pngSize":list(pic.size),
                             "pngSha256":digest} for v,pic,digest in (second,close,nested)]
        test_point(client,sid,root,recorder,case,"pink",nested)
        if config["stale"]:
            (root/"move").touch()
            require(wait_for(lambda:(root/"ready-1").exists()),"receiver did not move")
            case["afterMoveGeometry"]=json.loads((root/"ready-1").read_text())
            test_point(client,sid,root,recorder,case,"pink",nested,stale=True)
            case["reobservations"]=1
            updated=snapshot(client,sid)
            here,_=locate(updated[1],"pink")
            recovered=snapshot(client,sid,view_id=updated[0]["view_id"],region={
                "x":here[0]-15,"y":here[1]-12,"width":31,"height":25},scale=1.63)
            test_point(client,sid,root,recorder,case,"pink",recovered,split="holdout")
        completed=recorder
        completed.close()
        recorder=None
        totals=app_events(root/"events")
        case["buttonEvents"]=list(completed.events)
        case["extraSideEffects"]=sum(e["target"] not in ("green","pink") for e in totals)
        require(len(totals)==len(completed.events)==2*(2+int(config["stale"])) and not case["extraSideEffects"],
                "final event totals do not match")
        case["geometryFingerprint"]=sha(json.dumps([config["backend"],g],sort_keys=True).encode())
        case["status"]="PASS"
    finally:
        if recorder:recorder.close()
        client.call("sandbox_close",{"sandbox_id":sid})


def isolated(configs, fault=None):
    require(1<=len(configs)<=3 and all(type(c.get("dpi")) is int and 60<=c["dpi"]<=320
            and c.get("backend") in ("xvfb","xephyr") for c in configs),"invalid private display setup")
    work = Path(tempfile.mkdtemp(prefix="pointer-canary-"))
    for name in ("home","runtime","audio","journal","cu","bin"):
        (work/name).mkdir(mode=0o700)
    env = {"PATH":str(work/"bin")+":/usr/bin:/bin","HOME":str(work/"home"),"LANG":"C.UTF-8","XDG_RUNTIME_DIR":str(work/"runtime"),
           "OPENCODE_VISUAL_SANDBOX_AUDIO_RUNTIME":str(work/"audio"),"OPENCODE_VISUAL_SANDBOX_PRIVATE_ONLY":"1",
           "OPENCODE_AGENT_CONTROL_BAR":"/bin/true","OPENCODE_SCREEN_JOURNAL":str(work/"journal"),
           "OPENCODE_CU_STATE":str(work/"cu"),"NO_AT_BRIDGE":"1","LIBGL_ALWAYS_SOFTWARE":"1",
           "GALLIUM_DRIVER":"llvmpipe","__GLX_VENDOR_LIBRARY_NAME":"mesa",
           "OPENCODE_POINTER_CANARY_CHILD":"1","OPENCODE_POINTER_CANARY_NONCE":secrets.token_hex(16)}
    if fault is not None:
        env["OPENCODE_POINTER_CANARY_FAULT"]=json.dumps(fault)
    mesa=Path("/usr/share/glvnd/egl_vendor.d/50_mesa.json")
    if mesa.is_file():
        env["__EGL_VENDOR_LIBRARY_FILENAMES"]=str(mesa)
    outcome={"status":"FAIL","screens":[],"modelCalls":0,"desktopInputs":0}
    outer=None
    client=None
    try:
        if configs[0]["backend"]=="xephyr":
            outer=subprocess.Popen(["Xvfb","-displayfd","1","-screen","0","3200x1920x24","-nolisten","tcp","-noreset"],
                                   env=env,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
            number=outer.stdout.readline().strip()
            require(number.isdecimal(),"dedicated host Xvfb did not start")
            env["OPENCODE_VISUAL_SANDBOX_HOST_DISPLAY"]=":"+number
        with (work/"server.stderr").open("w") as log:
            client=Client(env,log,configs[0]["max_side"])
            client.request("initialize",{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"private-pointer-canary","version":"1"}})
            client.send({"method":"notifications/initialized","params":{}})
            for config in configs:
                # Select the actual native X server launch DPI in this private namespace only.
                # All screen sizes, rendering, events and coordinates still come from the unmodified X servers.
                executable = "Xephyr" if config["backend"] == "xephyr" else "Xvfb"
                launch = work/"bin"/executable
                launch.write_text('#!/bin/sh\nexec /usr/bin/'+executable+' -dpi '+str(config["dpi"])+' "$@"\n')
                launch.chmod(0o700)
                client.side=config["max_side"]
                case={"request":config,"status":"FAIL","points":[],"reobservations":0}
                outcome["screens"].append(case)
                run_screen(client,config,case,work)
        if len(outcome["screens"])==1 and outcome["screens"][0].get("calibration"):
            outcome["calibration"]=outcome["screens"][0]["calibration"]
        require(fault is None or outcome.get("calibration",{}).get("status")=="verified",
                "controlled dispatch displacement was not independently detected and corrected")
        outcome["status"]="PASS"
    except Exception as exc:
        outcome["diagnostic"]=type(exc).__name__+": "+str(exc)
        if (work/"server.stderr").exists():
            outcome["serverDiagnosticTail"]=(work/"server.stderr").read_text(errors="replace")[-700:]
    finally:
        if client:client.close()
        if outer:outer.terminate();outer.wait(timeout=3)
    return outcome


def run_canary(*, seed, profiles, backend="xephyr", expected_commit=None, expected_manifest=None, synthetic_offset=None):
    """Callable release/runtime gate. A result is valid only for the content and private displays it actually used."""
    before=identity(HERE)
    require(not expected_commit or before["sourceCommit"]==expected_commit,"unexpected candidate commit")
    require(not expected_manifest or before.get("manifestSha256")==expected_manifest,"unexpected manifest SHA-256")
    configs=[{"width":w,"height":h,"dpi":dpi,"gtk_scale":scale,"layout":layout,"max_side":side,"seed":seed+i,
              "backend":backend,"stale":i==0} for i,(w,h,dpi,scale,layout,side) in enumerate(profiles)]
    cmd=["bwrap","--unshare-all","--die-with-parent","--new-session","--ro-bind","/","/","--dev","/dev","--proc","/proc",
         "--tmpfs","/tmp","--tmpfs","/var/tmp","--tmpfs","/run","--tmpfs","/home","--ro-bind",str(HERE),"/tmp/pointer-candidate",
         "--dir","/tmp/.X11-unix","--clearenv","--setenv","PATH","/usr/bin:/bin","--setenv","HOME","/tmp",
         "--setenv","LANG","C.UTF-8","--chdir","/tmp/pointer-candidate","/usr/bin/python3","-B",
         "/tmp/pointer-candidate/"+Path(__file__).name,"--inner"]
    fault=None
    if synthetic_offset is not None:
        require(len(configs)==1 and len(synthetic_offset)==2 and all(type(n) is int and abs(n)<=32 for n in synthetic_offset)
                and any(synthetic_offset),"controlled private offset needs one screen and two bounded integer components")
        fault={"backend":"xdotool.absolute","gain":[1,1],"offset":list(synthetic_offset)}
    child=subprocess.run(cmd,input=json.dumps({"configs":configs,"fault":fault}),text=True,capture_output=True,timeout=20+12*len(configs))
    require(child.returncode in (0,1) and child.stdout.strip(),"isolated worker failed: "+child.stderr[-400:])
    result=json.loads(child.stdout)
    require(identity(HERE)==before,"candidate identity changed during pointer canary")
    result.update(schema="opencode.pointer-canary/1",identity=before,seed=seed,backend=backend,controlledFault=fault)
    return result


def main():
    if len(sys.argv)==5 and sys.argv[1]=="--receiver":
        from publish_pointer_canary_fixture import receiver
        try:
            receiver(Path(sys.argv[2]), json.loads(sys.argv[3]))
        except Exception as exc:
            (Path(sys.argv[2])/"receiver-error").write_text(type(exc).__name__+": "+str(exc))
            raise
        return 0
    if sys.argv[1:]==["--inner"]:
        control=json.load(sys.stdin)
        result=isolated(control["configs"],control.get("fault"))
        print(json.dumps(result))
        return int(result["status"]!="PASS")
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode",choices=("publish","runtime"),default="publish")
    parser.add_argument("--seed",type=int,default=None)
    parser.add_argument("--backend",choices=("xvfb","xephyr"),default="xephyr")
    parser.add_argument("--resolution",type=str)
    parser.add_argument("--dpi",type=int,default=96)
    parser.add_argument("--gtk-scale",type=int,choices=(1,2,3),default=1)
    parser.add_argument("--layout",choices=("windowed","maximized","fullscreen"),default="windowed")
    parser.add_argument("--model-max-side",type=int,default=769)
    parser.add_argument("--synthetic-offset",nargs=2,type=int,metavar=("DX","DY"),
                        help="exercise one known device displacement inside only this isolated receiver")
    parser.add_argument("--expect-commit")
    parser.add_argument("--expect-manifest-sha256")
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    seed=args.seed if args.seed is not None else secrets.randbits(31)
    try:
        if args.mode=="runtime":
            match=re.fullmatch(r"(\d{3,4})x(\d{3,4})",args.resolution or "1366x768")
            require(match,"use WIDTHxHEIGHT for resolution")
            w,h=map(int,match.groups())
            profiles=[(w,h,args.dpi,args.gtk_scale,args.layout)]
        else:
            require(not args.resolution,"choose --mode runtime for one actual resolution")
            profiles=PROFILES
        require(all(640<=p[0]<=4096 and 480<=p[1]<=2160 and 60<=p[2]<=320 for p in profiles),
                "screen coordinates or DPI are outside the private canary range")
        require(200<=args.model_max_side<=4096,"model max side is out of range")
        result=run_canary(seed=seed,profiles=[(*p,args.model_max_side) for p in profiles],backend=args.backend,
                          expected_commit=args.expect_commit,expected_manifest=args.expect_manifest_sha256,synthetic_offset=args.synthetic_offset)
        result["mode"]=args.mode
    except Exception as exc:
        result={"schema":"opencode.pointer-canary/1","status":"FAIL","seed":seed,"mode":args.mode,
                "diagnostic":type(exc).__name__+": "+str(exc)}
    data=json.dumps(result,indent=2)+"\n"
    if args.output:
        with tempfile.NamedTemporaryFile("w",dir=args.output.parent,prefix=".pointer-canary-",delete=False) as stream:
            stream.write(data)
            tmp=Path(stream.name)
        try:
            tmp.replace(args.output)
        finally:
            tmp.unlink(missing_ok=True)
    else:
        sys.stdout.write(data)
    return int(result["status"]!="PASS")


if __name__=="__main__":
    sys.exit(main())
