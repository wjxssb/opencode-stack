"use strict";
const $ = s => document.querySelector(s);
const LANES = ["answer", "scene", "speech", "sound", "music", "av_link", "inference", "measure", "uncertain", "note"];
const NAMES = {answer: "回答", scene: "画面", speech: "语音", sound: "声音", music: "音乐", av_link: "音画关联", inference: "推测", measure: "测量", uncertain: "不确定", summary: "概要", note: "说明"};
let cur = null, events = [], sel = null, crop = null, es = null;
const SID = new URLSearchParams(location.search).get("session") || ("web-" + Math.random().toString(36).slice(2, 10));

async function api(path, opt = {}) {
  const r = await fetch(path, {credentials: "same-origin", ...opt, headers: {"Content-Type": "application/json", ...(opt.headers || {})}});
  const j = r.headers.get("content-type")?.includes("json") ? await r.json() : null;
  if (!r.ok) throw new Error(j?.error ? j.error.code + ": " + j.error.message : r.status);
  return j;
}
const fmt = t => t == null ? "?" : `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

async function loadAssets() {
  const {assets} = await api("/api/assets");
  $("#assets").innerHTML = assets.map(a => `<li data-id="${a.asset_id}" class="${cur && cur.asset_id === a.asset_id ? "sel" : ""}">${esc(a.name)}<br><small>${a.kind} · ${fmt(a.duration)} · ${a.analyses} 段分析</small></li>`).join("");
}
$("#assets").onclick = e => { const li = e.target.closest("li"); if (li) openAsset(li.dataset.id); };

async function openAsset(id) {
  cur = await api("/api/assets/" + id);
  $("#empty").hidden = true; $("#viewer").hidden = false;
  $("#aname").textContent = cur.name;
  const v = cur.video?.[0], a = cur.audio?.[0];
  $("#ameta").textContent = [fmt(cur.duration), v && `${v.width}×${v.height} ${v.fps}fps`, a && `${a.channels}ch ${a.sample_rate}Hz`, cur.audio?.length > 1 && `${cur.audio.length} 条音轨`].filter(Boolean).join(" · ");
  const p = $("#player"); p.src = `/api/assets/${cur.asset_id}/media`; p.style.maxHeight = cur.kind === "audio" ? "60px" : "";
  sel = null; crop = null; $("#cropbox").hidden = true; $("#tlsel").hidden = true; selInfo();
  await loadTimeline(); renderJobs(cur.jobs); loadAssets();
  fetch(`/api/sessions/${SID}/touch`, {method: "POST"});
}

async function loadTimeline() {
  const r = await api(`/api/assets/${cur.asset_id}/timeline?limit=2000`);
  events = r.events; drawTimeline();
}
function drawTimeline() {
  const D = cur.duration || 1, lanes = $("#tllanes");
  $("#tlcover").innerHTML = (cur.coverage || []).map(c => `<i style="left:${c.start / D * 100}%;width:${(c.end - c.start) / D * 100}%"></i>`).join("");
  lanes.innerHTML = LANES.map((k, i) => `<div class="lane" style="top:${i * 13}px" title="${NAMES[k]}"></div>`).join("") +
    events.filter(e => e.t0 != null && LANES.includes(e.kind)).map(e => {
      const i = LANES.indexOf(e.kind), w = Math.max(0.3, ((e.t1 ?? e.t0 + 1) - e.t0) / D * 100);
      return `<div class="ev" data-e="${e.event_id}" title="${esc(NAMES[e.kind] + " " + fmt(e.t0) + "  " + e.text)}" style="top:${i * 13}px;left:${e.t0 / D * 100}%;width:${w}%;background:var(--${e.kind})"></div>`;
    }).join("");
}
function tlTime(ev) { const r = $("#tl").getBoundingClientRect(); return Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width)) * (cur.duration || 0); }
let drag = null;
$("#tl").onmousedown = ev => {
  const hit = ev.target.closest(".ev");
  if (hit && !ev.shiftKey) { showEvidence(+hit.dataset.e); $("#player").currentTime = events.find(x => x.event_id == hit.dataset.e).t0; return; }
  if (ev.shiftKey) { drag = tlTime(ev); sel = [drag, drag]; } else $("#player").currentTime = tlTime(ev);
};
window.addEventListener("mousemove", ev => { if (drag == null) return; const t = tlTime(ev); sel = [Math.min(drag, t), Math.max(drag, t)]; drawSel(); });
window.addEventListener("mouseup", () => { if (drag != null) { drag = null; if (sel[1] - sel[0] < 1) sel = null; drawSel(); } });
function drawSel() {
  const s = $("#tlsel"), D = cur.duration || 1;
  if (!sel) { s.hidden = true; selInfo(); return; }
  s.hidden = false; s.style.left = sel[0] / D * 100 + "%"; s.style.width = (sel[1] - sel[0]) / D * 100 + "%"; selInfo();
}
function selInfo() { $("#selinfo").textContent = (sel ? `选区 ${fmt(sel[0])}–${fmt(sel[1])}` : "未选片段（复查用当前位置前后 15 秒）") + (crop ? " · 已框选画面区域" : ""); }
$("#player").ontimeupdate = () => { if (cur) $("#tlhead").style.left = ($("#player").currentTime / (cur.duration || 1) * 100) + "%"; };

// Alt-drag on the picture: region for a close look
let cdrag = null;
$("#playerbox").addEventListener("mousedown", ev => {
  if (!ev.altKey || cur?.kind !== "video") return; ev.preventDefault();
  const r = $("#player").getBoundingClientRect(); cdrag = {x: (ev.clientX - r.left) / r.width, y: (ev.clientY - r.top) / r.height, r};
});
window.addEventListener("mousemove", ev => {
  if (!cdrag) return; const {r} = cdrag, x = (ev.clientX - r.left) / r.width, y = (ev.clientY - r.top) / r.height;
  crop = [Math.min(cdrag.x, x), Math.min(cdrag.y, y), Math.abs(x - cdrag.x), Math.abs(y - cdrag.y)].map(v => Math.max(0, Math.min(1, v)));
  const b = $("#cropbox"); b.hidden = false; Object.assign(b.style, {left: crop[0] * 100 + "%", top: crop[1] * 100 + "%", width: crop[2] * 100 + "%", height: crop[3] * 100 + "%"});
});
window.addEventListener("mouseup", () => { if (cdrag) { cdrag = null; if (crop && (crop[2] < .05 || crop[3] < .05)) { crop = null; $("#cropbox").hidden = true; } selInfo(); } });

async function submit(kind, question) {
  if (!cur) return;
  const body = {asset_id: cur.asset_id, kind, session_id: SID, priority: "interactive"};
  if (question) body.question = question;
  if (sel) { body.start = sel[0]; body.end = sel[1]; }
  else if (kind === "detail") { const t = $("#player").currentTime; body.start = Math.max(0, t - 15); body.end = Math.min(cur.duration, t + 15); }
  if (crop && (kind === "detail" || question)) { body.options = {crop}; if (kind !== "detail") body.budget = "detail"; }
  try { const j = await api("/api/jobs", {method: "POST", body: JSON.stringify(body)}); follow(j.job_id); refreshJobs(); }
  catch (e) { alert(e.message); }
}
document.querySelectorAll(".actions button").forEach(b => b.onclick = () => submit(b.dataset.kind));
$("#askform").onsubmit = e => { e.preventDefault(); const q = $("#question").value.trim(); if (q) submit("ask", q); };

function follow() {
  if (es) return;
  es = new EventSource("/api/events");
  es.onmessage = m => {
    const ev = JSON.parse(m.data);
    if (ev.kind === "segment" && ev.state === "COMPLETED" && cur) { api("/api/assets/" + cur.asset_id).then(a => { cur.coverage = a.coverage; loadTimeline(); }); }
    refreshJobs();
  };
}
async function refreshJobs() { if (!cur) return; const {jobs} = await api("/api/jobs?asset_id=" + cur.asset_id + "&limit=15"); renderJobs(jobs); }
function renderJobs(jobs) {
  $("#jobs").innerHTML = (jobs || []).map(j => {
    const p = j.progress || {}, pct = p.total ? (p.done / p.total * 100) : 0;
    const span = j.span_start != null ? ` ${fmt(j.span_start)}–${fmt(j.span_end)}` : "";
    const act = ["QUEUED", "PLANNING", "RUNNING"].includes(j.state) ? `<button data-c="${j.job_id}">取消</button>` :
      ["FAILED", "CANCELLED", "PARTIAL"].includes(j.state) ? `<button data-r="${j.job_id}">继续</button>` : `<button data-v="${j.job_id}">结果</button>`;
    return `<li><span class="st ${j.state}">${j.state}</span> ${NAMES[j.kind] || j.kind}${span} ${act}<div class="bar"><i style="width:${pct}%"></i></div>
      <span class="muted">${p.done ?? 0}/${p.total ?? "?"} 段 · ${esc(j.question || "")} ${j.error ? "· " + esc(j.error.code) : ""}<br>session ${esc(j.session_id || "-")} · trace ${esc(j.trace_id)}</span></li>`;
  }).join("");
}
$("#jobs").onclick = async e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.c) await api(`/api/jobs/${b.dataset.c}/cancel`, {method: "POST"});
  if (b.dataset.r) await api(`/api/jobs/${b.dataset.r}/resume`, {method: "POST"});
  if (b.dataset.v) { const j = await api(`/api/jobs/${b.dataset.v}`); $("#evidence").innerHTML = (j.analyses || []).map(a => `<b>${fmt(a.start)}–${fmt(a.end)}</b> (${a.mode})\n${esc(a.text)}`).join("\n\n") || "无结果"; }
  refreshJobs();
};

async function showEvidence(id) {
  const e = events.find(x => x.event_id === id); if (!e) return;
  const a = await api("/api/analyses/" + e.analysis_id);
  const img = cur.kind === "video" && e.t0 != null ? `<img src="/api/assets/${cur.asset_id}/frame?t=${e.t0}&w=640">` : "";
  const m = a.model || {}, t = a.timings || {};
  $("#evidence").innerHTML = `<span class="kind" style="background:var(--${e.kind})">${NAMES[e.kind]}</span><b>${fmt(e.t0)}${e.t1 != null ? "–" + fmt(e.t1) : ""}</b> ${esc(e.who || "")}\n${esc(e.text)}\n${img}` +
    `<span class="muted">来源：模型感知 ${esc(m.profile)} ${esc(m.quant || "")} · 片段 ${fmt(a.start)}–${fmt(a.end)} · ${a.mode}\n` +
    `输入 ${t.input_tokens ?? "?"} tokens · 预填 ${t.prefill_s ?? "?"} s · 生成 ${t.decode_tok_s ?? "?"} tok/s · 显存峰值 ${t.vram_peak_ours_mib ?? "?"} MiB\n` +
    `analysis ${a.analysis_id} · job ${esc(a.job_id)} · trace ${esc(a.trace_id)} · bundle ${esc((a.bundle_sha256 || "").slice(0, 12))}</span>`;
}

$("#searchform").onsubmit = async e => {
  e.preventDefault(); const q = $("#sq").value.trim(); if (!q) return;
  const {hits} = await api("/api/search?q=" + encodeURIComponent(q));
  $("#hits").innerHTML = hits.map(h => `<li data-a="${h.asset_id}" data-t="${h.t0 ?? 0}"><span class="kind" style="background:var(--${h.kind})">${NAMES[h.kind] || h.kind}</span>${fmt(h.t0)} ${esc(h.text.slice(0, 120))}</li>`).join("") || "<li>无结果</li>";
};
$("#hits").onclick = async e => { const li = e.target.closest("li[data-a]"); if (!li) return; await openAsset(li.dataset.a); $("#player").currentTime = +li.dataset.t; };

$("#addform").onsubmit = async e => {
  e.preventDefault(); const v = $("#addref").value.trim(); if (!v) return;
  try { const r = await api("/api/assets", {method: "POST", body: JSON.stringify(/^https?:/.test(v) ? {url: v, session_id: SID} : {path: v, session_id: SID})}); $("#addref").value = ""; openAsset(r.asset.asset_id); }
  catch (err) { alert(err.message); }
};

// chunked, resumable upload (8 MiB chunks; a broken upload continues from the server's offset)
async function upload(file) {
  const row = document.createElement("div"); row.className = "muted"; $("#uploads").append(row);
  const key = "up:" + file.name + ":" + file.size + ":" + file.lastModified;
  let id = localStorage.getItem(key), off = 0;
  if (id) { try { off = (await api("/api/uploads/" + id)).received; } catch { id = null; } }
  if (!id) { id = (await api("/api/uploads", {method: "POST", body: JSON.stringify({name: file.name, size: file.size, session_id: SID})})).upload_id; localStorage.setItem(key, id); }
  const CH = 8 << 20;
  while (off < file.size) {
    row.textContent = `${file.name} ${(off / file.size * 100).toFixed(0)}%`;
    const r = await fetch(`/api/uploads/${id}?offset=${off}`, {method: "PUT", credentials: "same-origin", body: file.slice(off, off + CH)});
    const j = await r.json(); if (!r.ok) { row.textContent = file.name + " 失败：" + j.error?.message; return; }
    off = j.received;
  }
  const r = await api(`/api/uploads/${id}/finish`, {method: "POST"}); localStorage.removeItem(key);
  row.remove(); openAsset(r.asset.asset_id);
}
const drop = $("#drop");
drop.ondragover = e => { e.preventDefault(); drop.classList.add("on"); };
drop.ondragleave = () => drop.classList.remove("on");
drop.ondrop = e => { e.preventDefault(); drop.classList.remove("on"); [...e.dataTransfer.files].forEach(upload); };
document.body.ondragover = e => e.preventDefault(); document.body.ondrop = e => { e.preventDefault(); [...e.dataTransfer.files].forEach(upload); };
$("#file").onchange = e => [...e.target.files].forEach(upload);

async function v100() {
  try {
    const r = await api("/api/v100");
    if (!r.reachable) { $("#v100").innerHTML = `V100 <b>不可达</b> ${esc(r.error.code)}`; return; }
    const e = r.engine, c = r.card || {};
    const holds = (r.holds || []).length;
    $("#v100").innerHTML = `V100 <b>${e.state}</b>${e.mode ? " (" + e.mode + ")" : ""} · 显存 ${c.used_mib ?? "?"}/${c.total_mib ?? "?"} MiB · 本服务 ${c.ours_mib ?? 0} · 语音 ${c.speech_mib ?? 0} · 检索 ${c.rag_mib ?? 0}` +
      ` · 队列 ${r.queue.length}${holds ? " · 保持 " + holds : ""}${r.rag?.paused_by_us ? " · 检索已暂停" : ""}${r.thermal_now?.temp_c ? " · " + r.thermal_now.temp_c + "°C" : ""}`;
  } catch (e) { $("#v100").textContent = "V100 ?"; }
}
setInterval(v100, 5000); v100(); loadAssets(); follow();
setInterval(() => cur && fetch(`/api/sessions/${SID}/touch`, {method: "POST"}), 60000);
window.addEventListener("beforeunload", () => navigator.sendBeacon(`/api/sessions/${SID}/end`));
