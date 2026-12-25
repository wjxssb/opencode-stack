"""Observation lineage and on-demand recovery using the existing screen journal and CU task checkpoint."""
import base64
import hashlib
import json
import re
import struct
import uuid


def xywh(r):
    return [r[k] for k in ("x","y","width","height")]


def intersection(a,b):
    x,y = max(a[0],b[0]), max(a[1],b[1])
    w,h = min(a[0]+a[2],b[0]+b[2])-x, min(a[1]+a[3],b[1]+b[3])-y
    return [x,y,w,h] if w > 0 and h > 0 else None


def outside(rect, full):
    x,y,w,h = rect
    W,H = full
    return [r for r in ([0,0,W,y],[0,y+h,W,H-y-h],[0,y,x,h],[x+w,y,W-x-w,h]) if r[2] and r[3]]


def describe(view, image, box, args):
    rect = xywh(view["region"])
    parent = (getattr(box,"views",{}) or {}).get(args.get("_parent_view"))
    prior = (parent or {}).get("spatial") or {}
    whole = rect == [0,0,*image.size]
    root_space = "x11-root-pixel" if getattr(box,"gui",False) else "terminal-window-pixel"
    observed_id = view["view_id"]
    owner = image.info.get("gesture_owner")
    windows = []
    for record in image.info.get("window_context") or ():
        if len(record) == 9:
            wid,_,_,_,x,y,w,h,mapped = record
        elif len(record) == 6:
            wid,_,x,y,w,h = record
            mapped = None
        else:
            continue
        bounds = [x,y,w,h]
        area = intersection(bounds,rect)
        if area:
            windows.append({"window_id":wid,"root_rect":bounds,"observed_window_rect":[area[0]-x,area[1]-y,area[2],area[3]],
                            "mapped":None if mapped is None else mapped == 2,"active":bool(owner and wid == owner[1]),"covered_by":[]})
    for i,win in enumerate(windows):
        if win["mapped"]:
            for above in windows[i+1:]:
                overlap = intersection(win["root_rect"], above["root_rect"])
                if overlap and above["mapped"]:
                    win["covered_by"].append({"window_id":above["window_id"],"root_rect":overlap})
    frame_hash = image.info.get("native_pixel_hash")
    if not frame_hash:
        frame_hash = hashlib.sha256(image.tobytes()).hexdigest()
        image.info["native_pixel_hash"] = frame_hash
    parent_rect = xywh(parent["region"]) if parent else [0,0,*image.size]
    is_crop = rect != parent_rect
    bounds = {"space":root_space,"rect":rect}
    return {"id":observed_id,"region_id":"region_"+observed_id,"sandbox_id":box.id,
            "parent_id":parent["view_id"] if parent else None,
            "parent_source_pixel_sha256":prior.get("source_pixel_sha256"),
            "frame_id":image.info.get("frame_id"),"kind":"full" if whole else "crop","crop_depth":prior.get("crop_depth",0)+int(is_crop),
            "resample_depth":prior.get("resample_depth",0)+int(rect[2:] != [view["width"],view["height"]]),
            "captured_at":view["captured_at"],"source":image.info.get("capture_source","screen_capture"),
            "source_version":image.info.get("capture_version"),"source_pixel_sha256":frame_hash,"source_size":list(image.size),
            "source_mode":image.mode,"environment":image.info.get("display_environment"),
            "windows":windows,"focus":list(owner) if owner else None,
            "coverage":{"at_capture":bounds,"outside_this_observation":outside(rect,image.size),
                        "unverified":"Covered contents and areas outside this observation are unknown."},
            "mapping":{"from":"returned-image-pixel","to":root_space,"root_rect":rect,
                       "encoded_size":[view["width"],view["height"]],"scale_fraction":[[rect[2],view["width"]],[rect[3],view["height"]]],
                       "parent_root_rect":parent_rect,"rotation":0,"padding":[0,0,0,0],
                       "quantization":"floor of the source-space center of a returned pixel; crop edges round outward",
                       "model_ingress":"Core binds the submitted provider image by byte hash."},
            "intent":str(args.get("intent") or args.get("find_control") or "")[:240],
            "held_at_capture":image.info.get("input_state"),"grid_overlay":view.get("grid"),
            "target_status":"Candidates require fresh validation at input."}


def bind(call, part, view_id, kind="view"):
    pending = getattr(call,"visual_parts",None)
    if pending is not None:
        pending[id(part)] = (part,view_id,kind)


def public_asset(asset):
    return {k:asset[k] for k in ("sha256","width","height","bytes")}


def png_size(raw):
    if len(raw) < 24 or raw[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        return None
    return list(struct.unpack(">II",raw[16:24]))


def targets(s, box, view):
    rect = xywh(view["region"])
    items = []
    for key, value in view.get("detail_spots",{}).items():
        l,t,r,b = value["bounds"]
        items.append({"target_id":view["view_id"]+"/"+key,"spot":key,"root_rect":[rect[0]+l,rect[1]+t,r-l,b-t],
                      "source":"visible_shape","confidence":None})
    listed = view.get("semantic_snapshot") or []
    for part in listed:
        area = intersection(rect,part["box"])
        if not area:
            continue
        entry = {"target_id":view["view_id"]+"/"+part["id"],"part":part["id"],"role":part.get("role"),
                 "name":"" if "password" in (part.get("role") or "") else (part.get("name") or "")[:120],"root_rect":list(part["box"]),"source":"AT-SPI","confidence":None}
        match = [t["target_id"] for t in items if t.get("spot") and intersection(t["root_rect"],entry["root_rect"]) == t["root_rect"]]
        if match:
            entry["contains_visual_candidates"] = match
        items.append(entry)
    return items


TILES = ("tiles", "sheet_tiles")          # how the pieces of a composite picture are named wherever one is told


def unrepeated(value):
    """value without the places on the screen that its pictures carry themselves (their _meta): a view's geometry, each tile's of a composite.
    The caller aims by view_id, cell, spot or part; one zoom repeated them in 14,000 characters of text (2026-12-22).
    By name, never by looks: any list of things with a place was taken for tiles once, and sandbox_frames lost its frames and the notes about
    earlier steps the words the pictures belong to (2026-12-23)."""
    if isinstance(value, list):
        return [unrepeated(v) for v in value]
    if not isinstance(value, dict):
        return value
    tiled = lambda v: isinstance(v, list) and bool(v) and all(isinstance(t, dict) and "geometry" in t for t in v)
    return {k: unrepeated(v) for k, v in value.items() if not (k == "geometry" and "view_id" in value) and not (k in TILES and tiled(v))}


def attach(s, box, result, note):
    session = s.caller()
    if (not box or not session or not s.owned_by_caller(box) or not getattr(box,"gui",False)
            or getattr(s.CALL,"request_tool",None) in {"sandbox_history","sandbox_vision_check","sandbox_vision_verify"}):
        return
    action = (note.get("step") or {}).get("id") if isinstance(note.get("step"),dict) else None
    bindings = getattr(s.CALL,"visual_parts",{}) or {}
    views = getattr(box,"views",{})
    records = []
    details = []
    journal = s.screen_journal()
    images = [p for p in result.get("content",()) if p.get("type")=="image"]
    if not images:
        return
    task = s.cu_step.Task(session) if journal else None
    for index,part in enumerate(images):
        raw = base64.b64decode(part["data"])
        size = png_size(raw)
        if not size:
            continue
        sha = hashlib.sha256(raw).hexdigest()
        match = bindings.get(id(part))
        view = views.get(match[1]) if match and match[0] is part else None
        kind = match[2] if view else "presentation"
        if not view:
            candidates = [v for v in views.values() if v["sha256"] == sha]
            if len(candidates)==1:
                view,kind = candidates[0],"view"
        affine = bool(view and kind=="view" and view["sha256"]==sha and size == [view["width"],view["height"]])
        sp = (view or {}).get("spatial") or {}
        oid = view["view_id"] if affine else "obs_"+uuid.uuid4().hex[:16]
        parent = sp.get("parent_id") if affine else (view or {}).get("view_id")
        brief = {"id":oid,"sha256":sha,"image_index":index,"kind":sp["kind"] if affine else kind,"actionable":affine}
        if parent:
            brief["parent_id"] = parent
        if affine:
            brief.update(source_size=sp["source_size"],region=xywh(view["region"]))
        if affine:
            view["encoded_geometry"] = {"sha256":sha,"size":size,"root_rect":list(sp["mapping"]["root_rect"])}
        records.append(brief)
        record = dict(sp) if affine else {"id":oid,"parent_id":parent,"kind":kind,"mapping":None}
        record.update(image_index=index, action_id=action, task_goal=task.data.get("goal") if task else None, actionable_at_capture=affine, emitted_sha256=sha,
                      emitted_size=size, traceparent=getattr(s.CALL,"traceparent",None),
                      execution=getattr(s.CALL,"execution",None))
        if affine:
            record["targets"] = targets(s,box,view)
            if not record["intent"]:
                record["intent"] = str(note.get("intent") or (note.get("step") or {}).get("intent") or "")[:240]
        # where the emitted picture lies on the screen, as the part said it (server.png: its maker's stamp)
        record["geometry"] = (part.get("_meta") or {}).get("opencode.screen-geometry/1")
        if journal:
            emitted = public_asset(journal.put_bytes(raw,"png",size))
            record["emitted"] = emitted
            if affine and (src := s.view_picture(view)) is not None:
                # A crop authorizes exactly its observed source region. Other pixels of the root stay outside recovery.
                if not view.get("grid") and size == list(src.size) and not view.get("annotated"):
                    record["native_region"], record["native_geometry"] = emitted, record["geometry"]
                else:
                    record["native_region"] = public_asset(journal.put_image(src))
                if view.get("geometry"):
                    import coordinate_mapping
                    record["native_geometry"] = {"geometry": coordinate_mapping.scaled(view["geometry"], src.size)}
            journal.event("change","visual-observation",card=box.label,owner=box.id,session=session,
                          step=oid,actor="agent",keyframe=True,visual=record)
        details.append(record)
    if not records:
        return
    latest = next((r for r in reversed(details) if r["actionable_at_capture"]),details[-1])
    result.setdefault("_meta",{})["opencode.cu.visual.v1"] = {"sandbox_id":box.id,"observations":records,
                                                             **({"action_id":action} if action else {})}
    if journal:
        previous = getattr(box,"visual_checkpoint",None)
        checkpoint = {"observation_id":latest["id"],"region_id":latest.get("region_id"),"sandbox_id":box.id,
                      "action_id":action or (previous or {}).get("action_id"),"source":"screen_journal",
                      "held_at_capture":latest.get("held_at_capture"),"requires_fresh_observation_for_input":True}
        task.update(lambda data:data.update(visual_checkpoint=checkpoint))
        box.visual_checkpoint = checkpoint
    note["visual_context"] = {"observation_id":latest["id"],"history_tool":"sandbox_history",
                              **({"recording":"media_ingress_only"} if journal is None else {})}
    result["content"][0]["text"] = json.dumps(unrepeated(note),ensure_ascii=False)


def history(s, args, journal):
    """Find the row through the caller's authorised session first. A hash alone grants no access."""
    value = args.get("observation_id") or args.get("region_id") or args.get("target_id")
    if not isinstance(value,str) or not re.fullmatch(r"(?:region_)?(?:view|obs)_[0-9a-f]{16}(?:/[ps][0-9]+)?",value):
        raise s.ToolError("INVALID_ARGUMENT","Use the observation, region, or target identifier supplied by the tool.")
    oid,_,key = value.removeprefix("region_").partition("/")
    caller = s.caller()
    if not caller:
        raise s.ToolError("SESSION_REQUIRED","Visual evidence requires its owning session.")
    rows = [e for e in journal.events(step=oid,kinds=["change","visual_observation"],limit=4) if "visual" in e]
    row = next((r for r in rows if r.get("session")==caller or r.get("session") and s.related(r["session"],caller)),None)
    if row is None or (args.get("sandbox_id") and args["sandbox_id"] != row["owner"]):
        raise s.ToolError("OBSERVATION_UNAVAILABLE","This observation is unavailable in this session or has expired.")
    record = row["visual"]
    if key and not any(t["target_id"]==value for t in record.get("targets",[])):
        raise s.ToolError("UNKNOWN_TARGET","No such target in this observation.")
    result = {"historical":True,"actionable":False,"sandbox_id":row["owner"],"observation":record,
              "next":"Inspect the evidence. Obtain a current sandbox_screenshot before sending input."}
    recent = [e for e in journal.events(owner=row["owner"],session=row["session"],kinds=["change","visual_observation"],limit=96) if "visual" in e][:12]
    links = journal.events(step=oid,owner=row["owner"],session=row["session"],kinds=["visual_link","visual_failure"],limit=16)
    result["related_actions"] = [e["action_id"] for e in links if e.get("action_id")]
    result["diagnoses"] = [e["diagnosis"] for e in links if e.get("diagnosis")]
    result["recent_regions"] = [{"observation_id":e["step"],"region_id":v.get("region_id"),"root_rect":v["mapping"]["root_rect"],
                                 "captured_at":v["captured_at"]} for e in reversed(recent)
                                if (v:=e.get("visual",{})).get("mapping")]
    content = [{"type":"text","text":json.dumps(result,ensure_ascii=False)}]
    refs = []
    if args.get("images",True):
        for field in ("emitted","native_region"):
            asset = record.get(field) or {}
            sha = asset.get("sha256","")
            if not re.fullmatch("[0-9a-f]{64}",sha) or any(r["sha256"]==sha for r in refs):
                continue
            try:
                raw = journal.path(sha,"png").read_bytes()
            except FileNotFoundError:
                raise s.ToolError("EVIDENCE_EXPIRED","The recorded image has expired. A fresh observation is required.")
            if hashlib.sha256(raw).hexdigest()!=sha or png_size(raw)!=[asset["width"],asset["height"]]:
                raise s.ToolError("EVIDENCE_INVALID","The archived image does not match its receipt.")
            refs.append({"id":oid,"kind":"historical_"+field,"actionable":False,"sha256":sha,"image_index":len(refs)})
            meta = record.get("geometry" if field == "emitted" else "native_geometry") or \
                {"unstamped": "recorded before pictures carried their stamp"}
            content.append({"type":"image","mimeType":"image/png","data":base64.b64encode(raw).decode(),
                            "_meta":{"opencode.screen-geometry/1": meta}})
    return {"content":content,"_meta":{"opencode.cu.visual.v1":{"sandbox_id":row["owner"],"observations":refs}}}


def diagnose(note, request):
    """Identify the first evidenced break. Pixel changes alone cannot attribute an incorrect tool or claim."""
    named = [v for v in (note.get("error"), note.get("status"), note.get("reason")) if isinstance(v,str)]
    result = (note.get("step") or {}) if isinstance(note.get("step"),dict) else {}
    fault = {
        "POINTER_NOT_AT_TARGET":("input_execution","Inspect the intended root point and native pointer samples."),
        "COORDINATE_INPUT_PAUSED":("calibration","Inspect private calibration anchors and the display identity."),
        "VISION_CHECK_NEEDED":("image_readability","Inspect the clean source region at full detail."),
        "STALE_VIEW":("observation_freshness","Read a current view before choosing the target."),
        "PART_GONE":("semantic_freshness","Locate the control again in the current window."),
        "UNKNOWN_VIEW":("observation_reference","Retrieve its history or take a new observation."),
        "OUT_OF_BOUNDS":("selected_image_region","Inspect the parent region and image dimensions."),
        "GESTURE_INTERRUPTED":("input_interrupted","Inspect the partial sequence and current held state."),
        "OUTCOME_UNKNOWN":("outcome_verification","Verify the actual application state before any further input."),
        "HOLD_OUTCOME_UNKNOWN":("outcome_verification","Inspect the recorded release receipt and current application."),
        "NOT_SENT_NO_WINDOW_THERE":("target_location","Aim inside a window: its cells are listed in windows."),
        "NOT_SENT_TARGET_MISMATCH":("target_identity","The measured colour or label contradicts the intent; find the control that shows it."),
    }
    # a soft refusal says its code in status and its explanation in reason
    code = next((v for v in named if v in fault), named[0] if named else None)
    target = result.get("target") if isinstance(result.get("target"),dict) else {}
    if code in fault:
        stage,next_step = fault[code]
    elif target.get("mismatch"):
        stage,next_step = "target_identity","The input was sent against measured evidence; check its effect before going on."
    elif target.get("known_by") in ("picture_only","glyph") and (result.get("nothing_changed") or
            (note.get("completion_verification") or {}).get("status")=="pending_verification"):
        # The input went where it was aimed; what the control does was inferred from its picture (seen, not understood)
        stage,next_step = "target_meaning_unconfirmed","Hover it for a tooltip, compare it with its neighbours at full size, or make a reversible try."
    elif result.get("nothing_changed") or (note.get("completion_verification") or {}).get("status")=="pending_verification":
        stage,next_step = "unresolved","Compare the pre-action region and application state, inspect a tooltip or a neighbouring control."
    else:
        return None
    observed = note.get("readbacks")
    if observed is None and isinstance(note.get("clicked"),dict):
        observed = note["clicked"].get("landed")
    return {"stage":stage,"code":code,"observation_id":request.get("view_id"),"action_id":result.get("id"),
            "readback":observed,**({"target":target} if target else {}),"root_cause":"unresolved","next":next_step}


def target_args(s, box, args):
    named = args.get("target_id")
    if not named:
        return
    match = re.fullmatch(r"(view_[a-f0-9]{16})/([sp][0-9]+)",named) if isinstance(named,str) else None
    if not match or any(k in args for k in ("x","y","cell","spot","part","name")):
        raise s.ToolError("INVALID_ARGUMENT","Use one issued target_id on its own.")
    oid, label = match.groups()
    view = getattr(box,"views",{}).get(oid)
    if not view or args.get("view_id",oid)!=oid or s.snapshot_expired(view["time"],s.time.monotonic()):
        raise s.ToolError("STALE_VIEW","The target's original observation is unavailable for current input.")
    args["view_id"] = oid
    if label.startswith("s"):
        if label not in view.get("detail_spots",{}):
            raise s.ToolError("UNKNOWN_TARGET","This observation does not contain the target.")
        args["spot"] = label
    else:
        original = next((p for p in view.get("semantic_snapshot",[]) if p.get("id")==label),None)
        if not original:
            raise s.ToolError("UNKNOWN_TARGET","This observation does not contain the semantic node.")
        args["part"] = label
        args["_observed_semantic_identity"] = s.target_identity(original)
