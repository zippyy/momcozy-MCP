"use strict";
const $ = id => document.getElementById(id);
let token = "", session = 0, selection = 0, selected = "", cameras = [];
let statusTimer = null, imageTimer = null, photoURL = "", statusBusy = false, imageBusy = false, detectBusy = false;
let controller = null;
let regionDraft = null, regionSaved = null, regionReady = false, regionBusy = false, dragStart = null;
const regionFields = ["region-left", "region-top", "region-right", "region-bottom"];

function text(id, value) { $(id).textContent = value; }
function pill(id, label, kind) { $(id).className = "pill " + kind; text(id, label); }
function time(value) {
  const d = new Date(value);
  return value && !Number.isNaN(d.valueOf()) ? d.toLocaleString([], {month:"short",day:"numeric",hour:"numeric",minute:"2-digit",second:"2-digit"}) : "—";
}
function clearPhoto() {
  if (photoURL) URL.revokeObjectURL(photoURL);
  photoURL = "";
  $("photo").removeAttribute("src");
  $("photo").hidden = true;
  $("preview-placeholder").hidden = false;
  text("snapshot-time", "Request a fresh image from the camera.");
  text("snapshot-error", "");
  drawRegion();
}
function lock(message = "") {
  session++; selection++;
  if (controller) controller.abort();
  controller = null;
  clearTimeout(statusTimer); clearTimeout(imageTimer);
  token = ""; selected = ""; cameras = [];
  statusBusy = imageBusy = detectBusy = false;
  $("auto").checked = false;
  $("snapshot").disabled = $("detect").disabled = $("unlock").disabled = false;
  $("workspace").hidden = true; $("logout").hidden = true; $("login").hidden = false;
  $("token").value = ""; text("login-error", message);
  $("camera-list").replaceChildren(); $("history").replaceChildren(); clearActivity();
  clearPhoto(); resetRegion(); resetLLM(); resetVPN(); resetMedia(); pill("connection", "Locked", "neutral");
  $("token").focus();
}
async function api(path, method = "GET", image = false, body = undefined, vpn = false) {
  const key = token, activeSession = session, signal = controller.signal;
  const headers = {Authorization:"Bearer " + key};
  if (vpn && vpnAdmin) headers["X-Momcozy-VPN-Admin"] = vpnAdmin;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {method, headers, body:body === undefined ? undefined : JSON.stringify(body), cache:"no-store", credentials:"omit", signal});
  if (activeSession !== session) throw new Error("Session ended");
  if (response.status === 401) {
    lock("Invalid or expired token.");
    throw new Error("Authorization required");
  }
  if (!response.ok) {
    if (vpn) {
      let error = "Request failed";
      try { error = (await response.json()).error || error; } catch {}
      throw new Error(error);
    }
    throw new Error(response.status === 503 ? "Camera data unavailable" : "Request failed");
  }
  if (image) {
    if (!response.headers.get("content-type")?.startsWith("image/jpeg")) throw new Error("Invalid snapshot");
    return await response.blob();
  }
  return await response.json();
}
function endpoint(action, id = selected) { return "/api/cameras/" + encodeURIComponent(id) + "/" + action; }
function showStatus() {
  const list = $("camera-list");
  list.replaceChildren();
  for (const c of cameras) {
    const button = document.createElement("button");
    button.type = "button"; button.className = "camera-choice" + (c.camera_id === selected ? " selected" : "");
    button.setAttribute("aria-pressed", String(c.camera_id === selected));
    const dot = document.createElement("span"); dot.className = "dot " + (c.ready ? "on" : "off");
    const name = document.createElement("span"); name.className = "name"; name.textContent = c.label || c.camera_id;
    const state = document.createElement("span"); state.className = "small"; state.textContent = c.ready ? "Ready" : "Wait";
    button.append(dot, name, state);
    button.addEventListener("click", () => choose(c.camera_id));
    list.append(button);
  }
  const c = cameras.find(c => c.camera_id === selected);
  text("camera-title", c?.label || selected || "No cameras");
  pill("camera-ready", c?.ready ? "Stream ready" : c?.connected ? "Waiting for video" : "Unavailable", c?.ready ? "ready" : "bad");
  text("resolution", c?.ready && c.width && c.height ? c.width + " × " + c.height : "—");
  text("codec", c?.codec ? c.codec.toUpperCase() : "—");
  text("fps", c?.ready && c.fps ? c.fps : "—");
}
function showHistory(items) {
  const tbody = $("history"); tbody.replaceChildren();
  $("empty-history").hidden = items.length !== 0;
  const newest = items[0];
  text("people", newest?.error ? "Unavailable" : Number.isInteger(newest?.person_count) ? newest.person_count : "—");
  text("last-detection", newest ? time(newest.timestamp) : "No result yet");
  const details = [];
  if (newest?.model) details.push(newest.model);
  if (Number.isFinite(newest?.inference_ms)) details.push(Math.round(newest.inference_ms) + " ms inference");
  if (Array.isArray(newest?.passes)) details.push(newest.passes.map(p => p.replaceAll("_"," ")).join(" + "));
  if (newest?.recent_tracks?.length) details.push(newest.recent_tracks.length + " recently seen at last analysis, not detected in that frame");
  text("detector-details", details.join(" · "));
  for (const item of items) {
    const tr = document.createElement("tr"), stamp = document.createElement("td");
    stamp.textContent = time(item.timestamp);
    const result = document.createElement("td"), badge = document.createElement("span");
    badge.className = "pill " + (item.error ? "bad" : item.person_count > 0 ? "ready" : "neutral");
    badge.textContent = item.error ? "Unavailable" : Number.isInteger(item.person_count) ? item.person_count + (item.person_count === 1 ? " person" : " people") : "Unknown";
    result.append(badge);
    const confidence = document.createElement("td");
    const scores = Array.isArray(item.detections) ? item.detections.map(d => d.confidence).filter(Number.isFinite) : [];
    confidence.textContent = scores.length ? scores.map(n => (n * 100).toFixed(1) + "%").join(", ") : "—";
    tr.append(stamp, result, confidence); tbody.append(tr);
  }
}
const activityNames = {person:"Person", motion:"Motion", cry:"Cry-like audio"};
function activityLabel(state) {
  if (state?.active === true) return "Detected";
  if (state?.active === false) return "Not detected";
  return state?.status === "disabled" ? "Disabled" : "Unavailable";
}
function activityScore(state) {
  if (!Number.isFinite(state?.score)) return "—";
  return (state.score * 100).toFixed(1) + "%" + (state.kind === "motion" ? " changed" : " score");
}
function activityBadge(state) {
  const b = document.createElement("span");
  b.className = "pill " + (state?.active === true ? "ready" : state?.active === false || state?.status === "disabled" ? "neutral" : "bad");
  b.textContent = activityLabel(state);
  return b;
}
function clearActivity() {
  $("activity-states").replaceChildren(); $("activity-events").replaceChildren();
  $("activity-empty").hidden = false; text("activity-error","");
}
function showActivity(states, events) {
  clearActivity();
  for (const state of states) {
    const box = document.createElement("div"); box.className = "activity-state";
    const title = document.createElement("h3"); title.textContent = activityNames[state.kind] || state.kind;
    const score = document.createElement("p"); score.textContent = activityScore(state);
    box.append(title, activityBadge(state), score);
    const m = state.metrics || {};
    const details = [];
    if (Number.isFinite(m.threshold)) details.push("Threshold: " + (m.threshold * 100).toFixed(1) + "%");
    if (Number.isFinite(m.peak_score_5m)) details.push("5 min peak: " + (m.peak_score_5m * 100).toFixed(1) + "%");
    if (Number.isFinite(m.audio_rms_dbfs)) details.push("Audio: " + m.audio_rms_dbfs.toFixed(1) + " dBFS RMS");
    if (Number.isFinite(m.peak_audio_rms_dbfs_5m)) details.push("5 min peak RMS: " + m.peak_audio_rms_dbfs_5m.toFixed(1) + " dBFS");
    if (Number.isFinite(m.gain_db)) details.push("Gain: +" + m.gain_db.toFixed(1) + " dB");
    if (details.length) {
      const p = document.createElement("p"); p.textContent = details.join(" · "); box.append(p);
    }
    $("activity-states").append(box);
  }
  $("activity-empty").hidden = events.length !== 0;
  for (const event of events) {
    const row = document.createElement("tr");
    const stamp = document.createElement("td"); stamp.textContent = time(event.timestamp);
    const kind = document.createElement("td"); kind.textContent = activityNames[event.kind] || event.kind;
    const state = document.createElement("td"); state.append(activityBadge(event));
    const score = document.createElement("td"); score.textContent = activityScore(event);
    row.append(stamp, kind, state, score); $("activity-events").append(row);
  }
}
async function activityHistory() {
  if (!selected || !token) return;
  const current = session, camera = selection, id = selected;
  try {
    const [states, events] = await Promise.all([api(endpoint("activity", id)), api(endpoint("events", id))]);
    if (current === session && camera === selection) showActivity(states, events);
  } catch {
    if (current === session && camera === selection) {clearActivity(); text("activity-error","Activity unavailable.");}
  }
}
async function history() {
  if (!selected || !token) return;
  const current = session, camera = selection, id = selected;
  try {
    const items = await api(endpoint("detections", id));
    if (current === session && camera === selection) { showHistory(items); text("detect-error",""); }
  } catch {
    if (current === session && camera === selection) { showHistory([]); text("detect-error","History unavailable."); }
  }
}
function choose(id) {
  if (id === selected) return;
  selection++; selected = id;
  $("auto").checked = false;
  clearTimeout(imageTimer); clearPhoto(); showHistory([]); clearActivity();
  text("detect-error","");
  resetRegion(); resetLLM(); showStatus(); history(); activityHistory(); loadRegion(); llmStatus();
  window.platformClose?.(); window.platformRefresh?.(true);
  if (currentView === "timelapse") { closeRecording(); recordingGeneration++; recordingItems=[]; renderRecordings(); refreshTimelapses(); }
}
async function refreshStatus() {
  if (!token || statusBusy) return;
  const current = session;
  statusBusy = true;
  try {
    const result = await api("/api/cameras");
    if (current !== session) return;
    cameras = result;
    pill("connection", "Connected", "ready"); text("connection-note", "");
    if (!cameras.some(c => c.camera_id === selected)) choose(cameras[0]?.camera_id || "");
    showStatus();
    if (currentView === "live") syncLive();
    if (currentView === "timelapse") refreshTimelapses();
    window.platformRefresh?.(false);
    await Promise.all([history(), activityHistory(), llmStatus()]);
  } catch {
    if (current === session) {
      pill("connection", "Connection lost", "bad");
      text("connection-note", "Retrying camera status…");
      cameras = []; showStatus();
      if (currentView === "live") syncLive();
      showHistory([]); clearActivity(); clearPhoto();
    }
  } finally {
    if (current === session) {
      statusBusy = false; statusTimer = setTimeout(refreshStatus, 8000);
    }
  }
}
async function capture() {
  if (!selected || !token || imageBusy) return;
  const current = session, camera = selection, id = selected;
  imageBusy = true; $("snapshot").disabled = true; text("snapshot-error", "");
  clearTimeout(imageTimer);
  try {
    const blob = await api(endpoint("snapshot", id), "GET", true);
    if (current !== session || camera !== selection) return;
    if (photoURL) URL.revokeObjectURL(photoURL);
    photoURL = URL.createObjectURL(blob);
    $("photo").onload = drawRegion;
    $("photo").src = photoURL; $("photo").hidden = false;
    $("preview-placeholder").hidden = true;
    text("snapshot-time", "Received " + time(new Date().toISOString()));
  } catch {
    if (current === session && camera === selection) {
      clearPhoto(); text("snapshot-error", "No fresh snapshot available. Check camera status and try again.");
    }
  } finally {
    if (current === session) {
      imageBusy = false; $("snapshot").disabled = false;
      if ($("auto").checked) imageTimer = setTimeout(capture, 15000);
    }
  }
}
async function detect() {
  if (!selected || !token || detectBusy) return;
  const current = session, camera = selection, id = selected;
  detectBusy = true; $("detect").disabled = true; text("detect-error","");
  try {
    const result = await api(endpoint("detect", id), "POST");
    if (current === session && camera === selection) {
      await Promise.all([history(), activityHistory()]);
      if (result.error) text("detect-error", result.error);
    }
  } catch {
    if (current === session && camera === selection) text("detect-error", "Detection unavailable. Try again.");
  } finally {
    if (current === session) { detectBusy = false; $("detect").disabled = false; }
  }
}
function resetRegion() {
  regionDraft = regionSaved = null; regionReady = regionBusy = false; dragStart = null;
  $("region-editor").open = false;
  $("region-save").disabled = $("region-clear").disabled = true;
  setRegionFields([0,0,1,1]); text("region-status", "Loading region…"); drawRegion();
}
function setRegionFields(rect) {
  regionFields.forEach((id,i) => $(id).value = (rect[i]*100).toFixed(1));
}
function drawRegion() {
  const canvas = $("region-preview"), img = $("photo");
  const ctx = canvas.getContext("2d");
  const ready = !img.hidden && img.complete && img.naturalWidth > 0;
  canvas.width = ready ? img.naturalWidth : 640; canvas.height = ready ? img.naturalHeight : 360;
  ctx.fillStyle = "#070a10"; ctx.fillRect(0,0,canvas.width,canvas.height);
  if (ready) ctx.drawImage(img,0,0,canvas.width,canvas.height);
  else {ctx.fillStyle="#9daabd";ctx.font="18px system-ui";ctx.textAlign="center";ctx.fillText("Refresh snapshot to select a region",320,180);}
  if (regionDraft) {
    const [x1,y1,x2,y2] = regionDraft;
    const x=x1*canvas.width, y=y1*canvas.height, w=(x2-x1)*canvas.width, h=(y2-y1)*canvas.height;
    ctx.fillStyle="rgba(139,223,190,0.18)";ctx.fillRect(x,y,w,h);
    ctx.strokeStyle="#8bdfbe";ctx.lineWidth=Math.max(2,canvas.width/320);ctx.strokeRect(x,y,w,h);
  }
}
function regionMessage() {
  text("region-status", regionSaved ? "Saved crib region. Full-frame analysis plus crop is enabled." : "Full-frame analysis only.");
}
async function loadRegion() {
  if (!selected || !token) return;
  const current=session, camera=selection, id=selected;
  try {
    const result=await api(endpoint("region",id));
    if (current!==session || camera!==selection) return;
    regionSaved=result.region;regionDraft=regionSaved;regionReady=true;
    setRegionFields(regionDraft || [0,0,1,1]);
    $("region-save").disabled=$("region-clear").disabled=false;
    regionMessage();drawRegion();
  } catch {
    if (current===session && camera===selection) text("region-status","Region unavailable.");
  }
}
const validRegion = r => r.every(n=>Number.isFinite(n)&&n>=0&&n<=1) && r[2]-r[0]>=.079999 && r[3]-r[1]>=.079999;
function fieldsRegion() {
  return regionFields.map(id=>$(id).value==="" ? NaN : Number($(id).value)/100);
}
regionFields.forEach(id=>$(id).addEventListener("input",()=>{
  const r=fieldsRegion();
  if (validRegion(r)) {regionDraft=r;text("region-status","Unsaved region");drawRegion();}
}));
function regionPoint(event) {
  const b=$("region-preview").getBoundingClientRect();
  return [Math.max(0,Math.min(1,(event.clientX-b.left)/b.width)),Math.max(0,Math.min(1,(event.clientY-b.top)/b.height))];
}
$("region-preview").addEventListener("pointerdown",event=>{
  if (!regionReady||regionBusy||$("photo").hidden) return;
  dragStart=regionPoint(event);$("region-preview").setPointerCapture(event.pointerId);
});
$("region-preview").addEventListener("pointermove",event=>{
  if (!dragStart) return;
  const [x,y]=regionPoint(event);
  regionDraft=[Math.min(x,dragStart[0]),Math.min(y,dragStart[1]),Math.max(x,dragStart[0]),Math.max(y,dragStart[1])];
  setRegionFields(regionDraft);drawRegion();
});
function finishRegion(event) {
  if (!dragStart) return;
  dragStart=null;
  if (!regionDraft || !validRegion(regionDraft)) {regionDraft=regionSaved;setRegionFields(regionDraft||[0,0,1,1]);}
  else text("region-status","Unsaved region");
  drawRegion();
}
$("region-preview").addEventListener("pointerup",finishRegion);
$("region-preview").addEventListener("pointercancel",finishRegion);
$("region-editor").addEventListener("toggle",drawRegion);
async function saveRegion(value) {
  if (!selected||!token||!regionReady||regionBusy) return;
  if (value!==null&&!validRegion(value)) {text("region-status","Choose a valid region at least 8% wide and tall.");return;}
  const current=session,camera=selection,id=selected;
  regionBusy=true;$("region-save").disabled=$("region-clear").disabled=true;
  try {
    const result=await api(endpoint("region",id),"PUT",false,{region:value});
    if (current!==session||camera!==selection) return;
    regionSaved=result.region;regionDraft=regionSaved;
    setRegionFields(regionDraft||[0,0,1,1]);regionMessage();drawRegion();
  } catch {
    if (current===session&&camera===selection) text("region-status","Could not save region.");
  } finally {
    if (current===session&&camera===selection){regionBusy=false;$("region-save").disabled=$("region-clear").disabled=false;}
  }
}
$("region-form").addEventListener("submit",e=>{e.preventDefault();saveRegion(fieldsRegion());});
$("region-clear").addEventListener("click",()=>saveRegion(null));
$("login-form").addEventListener("submit", async e => {
  e.preventDefault();
  token = $("token").value.trim(); $("token").value = "";
  controller = new AbortController(); session++;
  const current = session;
  $("unlock").disabled = true; text("login-error", "");
  try {
    cameras = await api("/api/cameras");
    if (current !== session) return;
    $("login").hidden = true; $("workspace").hidden = false; $("logout").hidden = false;
    pill("connection","Connected","ready");
    choose(cameras[0]?.camera_id || "");
    showStatus(); refreshVPN(); setView("overview"); statusTimer = setTimeout(refreshStatus, 8000);
  } catch {
    if (current === session) lock("Could not connect to the dashboard. Check the service and token.");
  } finally {
    $("unlock").disabled = false;
  }
});
$("logout").addEventListener("click", () => lock());
$("snapshot").addEventListener("click", capture);
$("detect").addEventListener("click", detect);
$("auto").addEventListener("change", () => {
  clearTimeout(imageTimer);
  if ($("auto").checked) capture();
});
window.addEventListener("pagehide", () => lock());

let llmProfiles = [], llmBusy = false;
function resetLLM() {
  llmProfiles = []; $("llm-panel").hidden = true; $("llm-confirm").checked = false;
  $("llm-profile").replaceChildren(); $("llm-mode").value = "metadata";
  for (const id of ["llm-result","llm-result-meta","llm-error","llm-scope","llm-schedule"]) text(id,"");
}
function llmControls() {
  const profile = llmProfiles.find(p => p.id === $("llm-profile").value);
  const vision = profile?.vision === true;
  $("llm-mode").options[1].disabled = !vision;
  if (!vision) $("llm-mode").value = "metadata";
  const sendingImage = $("llm-mode").value === "vision";
  $("llm-confirm-label").hidden = !sendingImage;
  text("llm-scope", sendingImage ? (profile.image_scope === "region" ? "Sends only the saved camera region." : "Sends the full camera frame.") : "Sends recent person counts and activity scores; no images or audio.");
  $("llm-run").disabled = llmBusy || !profile || (sendingImage && !$("llm-confirm").checked);
}
function showLLMResult(result) {
  text("llm-result", result?.status === "ok" ? result.summary : result?.error || "No analysis yet.");
  text("llm-result-meta", result ? [result.model || result.profile, result.mode, result.person_observation?.replaceAll("_"," "), time(result.timestamp)].filter(Boolean).join(" · ") : "");
}
async function llmStatus() {
  if (!selected || !token) return;
  const current=session, camera=selection, id=selected;
  try {
    const info=await api(endpoint("llm",id));
    if (current!==session || camera!==selection) return;
    if (!info.enabled) { resetLLM(); return; }
    $("llm-panel").hidden=false;
    if (JSON.stringify(llmProfiles)!==JSON.stringify(info.profiles)) {
      const old=$("llm-profile").value; llmProfiles=info.profiles;
      const groups = new Map();
      const labels = {"commandcode-goat": "Command Code GOAT", "opencode-go": "OpenCode Go",
        "commandcode": "Command Code (general API)", "opencode": "OpenCode (pay-as-you-go)"};
      for (const p of llmProfiles) {
        if (!groups.has(p.provider)) {
          const group = document.createElement("optgroup");
          group.label = labels[p.provider] || p.provider;
          groups.set(p.provider, group);
        }
        const option = document.createElement("option");
        option.value = p.id;
        const subscription = p.provider === "commandcode-goat" || p.provider === "opencode-go";
        option.textContent = (subscription ? p.model : p.id+" · "+p.model) +
          (p.vision ? " · vision" : " · metadata");
        groups.get(p.provider).append(option);
      }
      $("llm-profile").replaceChildren(...groups.values());
      if (llmProfiles.some(p=>p.id===old)) $("llm-profile").value=old;
      $("llm-confirm").checked=false;
    }
    text("llm-schedule",info.automatic ? "Automatic: "+(llmProfiles.find(p=>p.id===info.automatic.profile)?.model || info.automatic.profile)+" · "+info.automatic.mode+" every "+info.automatic.interval_seconds+"s" : "Manual requests only.");
    if (!llmBusy) showLLMResult(info.latest);
    llmControls();
  } catch {
    if (current===session && camera===selection && !$("llm-panel").hidden) text("llm-error","AI analysis status unavailable.");
  }
}
async function runLLM() {
  if (!selected || !token || llmBusy || $("llm-run").disabled) return;
  const current=session, camera=selection, id=selected;
  const payload={profile:$("llm-profile").value, mode:$("llm-mode").value, confirm_image:$("llm-confirm").checked};
  llmBusy=true; $("llm-confirm").checked=false; llmControls(); text("llm-error",""); text("llm-result","Analyzing…");
  try {
    const result=await api(endpoint("llm",id),"POST",false,payload);
    if (current===session && camera===selection) showLLMResult(result);
  } catch {
    if (current===session && camera===selection) text("llm-error","Request rejected or unavailable. Check the profile, consent and request cooldown.");
  } finally {
    llmBusy=false;
    if (token && !$("llm-panel").hidden) { llmControls(); llmStatus(); }
  }
}
for (const id of ["llm-profile","llm-mode"]) $(id).addEventListener("change",()=>{$("llm-confirm").checked=false;llmControls();});
$("llm-confirm").addEventListener("change",llmControls);
$("llm-run").addEventListener("click",runLLM);

let vpnAdmin = "", vpnData = null, vpnBusy = false;
function resetVPN() {
  vpnAdmin = ""; vpnData = null; vpnBusy = false;
  $("vpn-admin").value = ""; $("zt-network").value = "";
  $("vpn-admin-form").hidden = false; $("ts-controls").hidden = $("zt-controls").hidden = true;
  $("ts-auth").hidden = true; $("ts-auth").removeAttribute("href");
  $("zt-networks").replaceChildren(); $("vpn-access-list").replaceChildren(); $("vpn-camera").replaceChildren();
  $("vpn-save").disabled = $("vpn-camera-save").disabled = true;
  $("vpn-camera-mode").value = "auto"; text("vpn-camera-route-status","");
  for (const id of ["ts-addresses","zt-addresses","ts-note","zt-note","vpn-access-note","vpn-error","vpn-route-result"]) text(id,"");
}
function vpnButton(label, callback, enabled=true) {
  const b=document.createElement("button"); b.type="button"; b.className="quiet"; b.textContent=label;
  b.disabled=!enabled; b.addEventListener("click",callback); return b;
}
function vpnText(tag, value, cls="") {
  const e=document.createElement(tag); e.textContent=value; e.className=cls; return e;
}
function renderVPN(info) {
  vpnData=info;
  if (!info.admin) vpnAdmin="";
  $("vpn-admin-form").hidden=info.admin || !info.admin_available;
  text("vpn-admin-note", info.admin ? "VPN settings unlocked for this tab." : info.admin_available ? "Read-only until unlocked. Find the token in data/vpn-admin-token on the Docker host." : "VPN admin token unavailable; check data folder permissions.");
  const ts=info.providers.tailscale, zt=info.providers.zerotier;
  for (const [p, label, id] of [[ts,"tailscale","ts"],[zt,"zerotier","zt"]]) {
    const ready=["Running","Online","Native / detected"].includes(p.state);
    pill(id+"-state",p.state || "Unknown",ready?"ready":"neutral");
    text(id+"-addresses",info.addresses.filter(a=>a.provider===label).map(a=>a.ip).join(", ") || "No assigned VPN IPv4");
    $(id+"-controls").hidden=!p.managed || !info.admin;
    text(id+"-note",p.managed ? (label==="zerotier" ? "Authorize new nodes in your ZeroTier controller." : "Authorize this node and approve subnet routes in your tailnet.") : ready ? "Native client: manage membership on the host." : "Start the "+label+" Compose profile to enable setup here.");
  }
  $("ts-connect").disabled=ts.state==="Running";
  $("ts-disconnect").disabled=!["Running","NeedsLogin","NeedsMachineAuth","Stopped"].includes(ts.state);
  $("ts-routes").checked=ts.accept_routes===true;
  $("ts-routes").disabled=ts.state!=="Running";
  $("ts-auth").hidden=true; $("ts-auth").removeAttribute("href");
  if (info.admin && ts.auth_url) {
    try {
      const url=new URL(ts.auth_url);
      if (url.protocol==="https:" && url.host==="login.tailscale.com" && !url.username && !url.password) {
        $("ts-auth").href=url.href; $("ts-auth").hidden=false;
      }
    } catch {}
  }
  $("zt-networks").replaceChildren();
  if (zt.node_id) $("zt-networks").append(vpnText("p","Node: "+zt.node_id,"small muted"));
  for (const n of zt.networks || []) {
    const row=document.createElement("div"); row.className="vpn-net-row";
    const detail=document.createElement("div");
    detail.append(vpnText("strong",n.name || n.id),vpnText("span",n.id+" · "+(n.state || "Unknown"),"small"),
      vpnText("span",(n.addresses || []).join(", ") || "Awaiting address","small"));
    const route=document.createElement("label"); route.className="check";
    const check=document.createElement("input"); check.type="checkbox"; check.checked=n.accept_routes===true || n.accept_routes===1;
    check.addEventListener("change",()=>vpnAction("zerotier","routes",{network:n.id,enabled:check.checked}));
    route.append(check,document.createTextNode("Accept managed routes"));
    row.append(detail,route,vpnButton("Leave",()=>{if(confirm("Leave this network? Remote cameras and dashboard access may disconnect.")) vpnAction("zerotier","leave",{network:n.id});}));
    $("zt-networks").append(row);
  }
  const list=$("vpn-access-list"); list.replaceChildren();
  const addresses=new Map(info.addresses.map(a=>[a.ip,a.provider]));
  for (const ip of info.selected) if(!addresses.has(ip)) addresses.set(ip,"Unavailable");
  for (const [ip,provider] of addresses) {
    const row=document.createElement("label"); row.className="vpn-address-row";
    const input=document.createElement("input"); input.type="checkbox"; input.value=ip; input.checked=info.selected.includes(ip);
    input.disabled=!info.admin || !info.editable;
    const detail=document.createElement("div");
    detail.append(vpnText("strong",ip+" · "+provider),
      vpnText("span",info.active.includes(ip)?"Listening":info.legacy&&input.checked?"Legacy relay configured":input.checked?"Waiting for listener":"Not exposed","small"));
    if (input.checked) detail.append(vpnText("span","http://"+ip+":"+info.port+"/ · /mcp","small"));
    row.append(input,detail); list.append(row);
  }
  if (!addresses.size) list.append(vpnText("p","No VPN IPv4 addresses found. Connect a VPN first.","small muted"));
  $("vpn-save").disabled=!info.admin || !info.editable || !addresses.size;
  text("vpn-access-note",info.legacy ? "Legacy MOMCOZY_VPN_IPS is set. Remove it and stop the vpn-dashboard profile before managing access here." : !info.editable ? "Dashboard-controlled listeners require MOMCOZY_BIND=127.0.0.1." : "Settings persist after restart. A removed address can disconnect your current session.");
  const old=$("vpn-camera").value;
  $("vpn-camera").replaceChildren(...cameras.map(c=>new Option(c.camera_id,c.camera_id)));
  if(cameras.some(c=>c.camera_id===old)) $("vpn-camera").value=old;
  $("vpn-route").disabled=!cameras.length;
  renderCameraRoute();
}
function renderCameraRoute() {
  const routes=vpnData?.camera_routes;
  const cid=$("vpn-camera").value;
  const current=routes?.cameras?.[cid];
  $("vpn-camera-mode").value=current?.mode || "auto";
  const editable=!!(routes?.available && vpnData?.admin && cid);
  $("vpn-camera-mode").disabled=$("vpn-camera-save").disabled=!editable;
  text("vpn-camera-route-status",!routes?.available ? "Camera routing service unavailable. Start the camera-routing Compose service." :
    !vpnData.admin ? "Unlock VPN administration to change routing." :
    "Saved: "+$("vpn-camera-mode").selectedOptions[0].textContent+" · "+(current?.state || "automatic")+
      (current?.interface?" via "+current.interface:"")+". Changing a camera route restarts only that camera's bridge.");
}
$("vpn-camera").addEventListener("change",renderCameraRoute);
$("vpn-camera-save").addEventListener("click",async()=>{
  if(vpnBusy || !vpnData?.admin || $("vpn-camera-save").disabled)return;
  const current=session, camera_id=$("vpn-camera").value, mode=$("vpn-camera-mode").value;
  vpnBusy=true; $("vpn-camera-save").disabled=true;
  text("vpn-error","Applying camera route…");
  try {
    const result=await api("/api/vpn/camera-route","POST",false,{camera_id,mode},true);
    if(current===session) {vpnData.camera_routes=result;renderCameraRoute();text("vpn-error","Camera route saved. Allow a few seconds to reconnect, then test route and live video.");}
  }catch(e){if(current===session)text("vpn-error",e.message);}
  finally{if(current===session){vpnBusy=false;refreshVPN();}}
});
async function refreshVPN() {
  if (!token || vpnBusy) return;
  const current=session, key=vpnAdmin; vpnBusy=true; $("vpn-refresh").disabled=true;
  try { const info=await api("/api/vpn","GET",false,undefined,true); if(current===session && key===vpnAdmin) renderVPN(info); }
  catch(e) { if(current===session) text("vpn-error",e.message); }
  finally { if(current===session){vpnBusy=false;$("vpn-refresh").disabled=false;} }
}
async function vpnAction(provider,action,extra={}) {
  if (!token || !vpnData?.admin || vpnBusy) return;
  const current=session; vpnBusy=true; text("vpn-error","Applying VPN settings…");
  try {
    await api("/api/vpn/action","POST",false,{provider,action,...extra},true);
    if(current===session) text("vpn-error","Settings applied. Refresh as needed after authorization.");
  } catch(e) { if(current===session) text("vpn-error",e.message); }
  finally { if(current===session){vpnBusy=false;await refreshVPN();} }
}
$("vpn-refresh").addEventListener("click",()=>{text("vpn-error","");refreshVPN();});
$("vpn-admin-form").addEventListener("submit",async e=>{
  e.preventDefault(); if(vpnBusy)return;
  vpnAdmin=$("vpn-admin").value.trim(); $("vpn-admin").value="";
  await refreshVPN(); if(!vpnData?.admin)text("vpn-error","VPN admin token not accepted.");
});
$("ts-connect").addEventListener("click",()=>vpnAction("tailscale","connect"));
$("ts-disconnect").addEventListener("click",()=>{if(confirm("Log out of Tailscale? Cameras and remote dashboard access may disconnect."))vpnAction("tailscale","disconnect");});
$("ts-routes").addEventListener("change",()=>vpnAction("tailscale","routes",{enabled:$("ts-routes").checked}));
$("zt-join").addEventListener("submit",e=>{e.preventDefault();const network=$("zt-network").value.trim();$("zt-network").value="";vpnAction("zerotier","join",{network});});
$("vpn-save").addEventListener("click",async()=>{
  if(vpnBusy||!vpnData?.admin)return;
  const addresses=[...$("vpn-access-list").querySelectorAll("input:checked")].map(e=>e.value);
  if(vpnData.selected.some(ip=>!addresses.includes(ip))&&!confirm("Remove selected VPN access? This may disconnect your current dashboard."))return;
  const current=session; vpnBusy=true;
  try { await api("/api/vpn/access","POST",false,{addresses},true); if(current===session)text("vpn-error","Saved. Allow up to five seconds for listeners to start."); }
  catch(e){if(current===session)text("vpn-error",e.message);}
  finally{if(current===session){vpnBusy=false;refreshVPN();}}
});
$("vpn-route").addEventListener("click",async()=>{
  if(vpnBusy||!$("vpn-camera").value)return;
  const current=session;vpnBusy=true;text("vpn-route-result","Testing route…");
  try {
    const r=await api("/api/vpn/route","POST",false,{camera_id:$("vpn-camera").value},true);
    if(current===session)text("vpn-route-result",r.destination+" via "+(r.interface||"unknown interface")+" ("+r.network+") · Source: "+(r.source||"unknown")+" · TCP 6668 "+(r.tcp_6668?"reachable":"unreachable")+". UDP media not verified.");
  }catch(e){if(current===session)text("vpn-route-result",e.message);}
  finally{if(current===session)vpnBusy=false;}
});

// Dedicated live, recording and enrollment views. Media is retained only in this
// unlocked tab's object URLs; all requests use the existing bearer authorization.
let currentView = "overview", livePaused = false, liveTiles = new Map();
let manageInfo = null, manageBusy = false, recordBusy = false, enrollmentBusy = false;
let recordingURL = "", recordingGeneration = 0, recordingLoad = 0;
let recordingItems = [];
function disposeTile(tile) {
  tile.stopped = true; clearTimeout(tile.timer);
  if (tile.url) URL.revokeObjectURL(tile.url);
  tile.url = ""; tile.image.removeAttribute("src");
}
function stopLive() {
  for (const tile of liveTiles.values()) disposeTile(tile);
  liveTiles.clear(); $("live-grid").replaceChildren();
}
function closeRecording() {
  recordingLoad++;
  const v = $("timelapse-video");
  v.pause(); v.removeAttribute("src"); v.load();
  $("timelapse-download").removeAttribute("href");
  $("timelapse-preview").hidden = true;
  if (recordingURL) URL.revokeObjectURL(recordingURL);
  recordingURL = "";
}
function resetMedia() {
  window.platformClose?.(); stopLive(); closeRecording(); recordingGeneration++; recordingItems = [];
  manageInfo = null; manageBusy = recordBusy = enrollmentBusy = false;
  $("manage-admin").value = ""; $("enrollment-form").reset(); $("discovery-form").reset();
  $("discovery-results").replaceChildren();
  $("timelapse-list").replaceChildren();
  for (const id of ["enroll-error","enroll-route-result","discovery-status","timelapse-error"]) text(id,"");
  setView("overview");
}
function setView(view) {
  if (!["overview","live","timelapse","enrollment","recordings","settings"].includes(view)) return;
  if (currentView !== view) { stopLive(); closeRecording(); recordingGeneration++; window.platformClose?.(); }
  currentView = view;
  for (const name of ["overview","live","timelapse","enrollment","recordings","settings"]) {
    $(name+"-view").hidden = name !== view;
    document.querySelector('[data-view="'+name+'"]').setAttribute("aria-pressed",String(name===view));
  }
  $("manage-access").hidden = !["enrollment","timelapse","recordings","settings"].includes(view);
  if (view !== "overview") { $("auto").checked = false; clearTimeout(imageTimer); clearPhoto(); }
  if (view === "live" && token) { livePaused=false; syncLive(); }
  if (["enrollment","timelapse","recordings","settings"].includes(view) && token) refreshManagement();
  if (token) window.platformRefresh?.(true);
  if (view === "timelapse" && token) { recordingItems=[]; renderRecordings(); refreshTimelapses(); }
}
for (const b of document.querySelectorAll("[data-view]")) b.addEventListener("click",()=>setView(b.dataset.view));
$("add-camera-nav").addEventListener("click",()=>setView("enrollment"));
$("vpn-nav").addEventListener("click",()=>{setView("overview");refreshVPN();});
function syncLive() {
  if (currentView !== "live" || !token || livePaused || document.hidden || window.hqActive?.()) return;
  const ids = new Set(cameras.map(c=>c.camera_id));
  for (const [id,tile] of liveTiles) if(!ids.has(id)){disposeTile(tile);tile.el.remove();liveTiles.delete(id);}
  for (const c of cameras) {
    const id=c.camera_id;
    if(liveTiles.has(id))continue;
    const el=document.createElement("article"); el.className="card live-tile";
    const head=document.createElement("div");head.className="card-header";
    const title=vpnText("h2",c.label || id); const badge=vpnText("span","Connecting","pill neutral");
    head.append(title,badge);
    const imageBox=document.createElement("div");imageBox.className="live-image";
    const image=document.createElement("img");image.alt="Live video from "+id;image.hidden=true;
    const placeholder=vpnText("div","Waiting for fresh video…","live-placeholder");
    imageBox.append(image,placeholder);
    const footer=document.createElement("div");footer.className="card-footer";
    const last=vpnText("span","Video only");const detail=vpnButton("Camera details",()=>{choose(id);setView("overview");});
    footer.append(last,detail,vpnButton("Full quality",()=>window.openHQ?.(id,false)),vpnButton("With audio",()=>window.openHQ?.(id,true),!!c.audio_ready));el.append(head,imageBox,footer);$("live-grid").append(el);
    const tile={el,image,placeholder,badge,last,url:"",timer:null,stopped:false};liveTiles.set(id,tile);
    liveLoop(id,tile,session);
  }
  $("live-empty").hidden=ids.size!==0;
  text("live-pause","Pause all");
}
async function liveLoop(id,tile,activeSession) {
  if(tile.stopped || session!==activeSession || currentView!=="live" || livePaused || document.hidden)return;
  let delay=170;
  try {
    const blob=await api(endpoint("live-frame",id),"GET",true);
    if(tile.stopped || session!==activeSession)return;
    const next=URL.createObjectURL(blob), previous=tile.url;
    tile.url=next;tile.image.src=next;tile.image.hidden=false;tile.placeholder.hidden=true;
    if(previous)URL.revokeObjectURL(previous);
    tile.badge.className="pill ready";tile.badge.textContent="Live";
    tile.last.textContent="Updated "+new Date().toLocaleTimeString();
  }catch{
    if(tile.stopped || session!==activeSession)return;
    if(tile.url)URL.revokeObjectURL(tile.url);
    tile.url="";tile.image.removeAttribute("src");tile.image.hidden=true;tile.placeholder.hidden=false;
    tile.badge.className="pill neutral";tile.badge.textContent="Waiting";
    tile.last.textContent="No fresh frame";delay=1000;
  }
  if(!tile.stopped&&session===activeSession)tile.timer=setTimeout(()=>liveLoop(id,tile,activeSession),delay);
}
$("live-pause").addEventListener("click",()=>{
  livePaused=!livePaused;
  if(livePaused){window.platformClose?.();stopLive();text("live-pause","Resume all");$("live-grid").append(vpnText("p","Live viewing paused.","muted"));}
  else{stopLive();syncLive();}
});
document.addEventListener("visibilitychange",()=>{
  if(currentView!=="live")return;
  if(document.hidden){window.platformClose?.();stopLive();}else if(!livePaused)syncLive();
});
function manageControls(){
  const admin=!!manageInfo?.admin;
  $("manage-admin-form").hidden=admin||!manageInfo?.admin_available;
  text("manage-note",admin?"Unlocked for this tab.":manageInfo?.admin_available?"Use the token in data/vpn-admin-token on the Docker host.":"Admin token unavailable. Check host data permissions.");
  $("enroll-add").disabled=$("enroll-test").disabled=$("discovery-start").disabled=!admin||!manageInfo?.enrollment||enrollmentBusy;
  text("enrollment-count",(manageInfo?.camera_count??cameras.length)+" / "+(manageInfo?.camera_limit??8)+" cameras");
  recordingEstimate();
  renderRecordings();
}
async function refreshManagement(){
  if(!token||manageBusy)return;
  const active=session;manageBusy=true;
  try{
    const info=await api("/api/management","GET",false,undefined,true);
    if(active!==session)return;
    manageInfo=info;manageControls();window.platformAdmin?.();
  }catch(e){if(active===session)text("manage-note",e.message);}
  finally{if(active===session)manageBusy=false;}
}
$("manage-admin-form").addEventListener("submit",async e=>{
  e.preventDefault();if(manageBusy)return;
  vpnAdmin=$("manage-admin").value.trim();$("manage-admin").value="";
  await refreshManagement();
  if(manageInfo?.admin){refreshVPN();window.platformRefresh?.(true);}else text("manage-note","Admin token not accepted.");
});
$("discovery-form").addEventListener("submit",async e=>{
  e.preventDefault();if(enrollmentBusy||!manageInfo?.admin)return;
  const active=session;enrollmentBusy=true;manageControls();
  $("discovery-results").replaceChildren();text("discovery-status","Checking TCP 6668…");
  try{
    const result=await api("/api/enrollment/discover","POST",false,{subnet:$("discovery-subnet").value.trim()},true);
    if(active!==session)return;
    for(const ip of result.candidates){
      $("discovery-results").append(vpnButton(ip,()=>{$("enroll-ip").value=ip;$("enroll-id").focus();}));
    }
    text("discovery-status",result.candidates.length?result.candidates.length+" candidate(s). Select an address to fill the form.":"No devices responded. Check subnet routing or enter a known camera IP.");
  }catch(e){if(active===session)text("discovery-status",e.message);}
  finally{if(active===session){enrollmentBusy=false;manageControls();}}
});
$("enroll-test").addEventListener("click",async()=>{
  if(enrollmentBusy||!manageInfo?.admin)return;
  const active=session;enrollmentBusy=true;manageControls();text("enroll-route-result","Testing…");
  try{
    const r=await api("/api/enrollment/test","POST",false,{ip:$("enroll-ip").value.trim()},true);
    if(active===session)text("enroll-route-result",(r.interface||"Unknown interface")+" · "+r.network+" · TCP 6668 "+(r.tcp_6668?"reachable":"unreachable")+". Actual media not verified. This tests the current OS route.");
  }catch(e){if(active===session)text("enroll-route-result",e.message);}
  finally{if(active===session){enrollmentBusy=false;manageControls();}}
});
$("enrollment-form").addEventListener("submit",async e=>{
  e.preventDefault();if(enrollmentBusy||!manageInfo?.admin)return;
  const file=$("enroll-file").files[0]; if(!file||file.size>16384){text("enroll-error","Choose a private credential JSON (max 16 KB).");return;}
  const active=session;enrollmentBusy=true;manageControls();text("enroll-error","Adding camera…");
  try{
    const credentials=JSON.parse(await file.text());
    if(active!==session)return;
    $("enroll-file").value="";
    const result=await api("/api/enrollment/add","POST",false,{
      id:$("enroll-id").value.trim(),ip:$("enroll-ip").value.trim(),route:$("enroll-route").value,
      codec:$("enroll-codec").value,detection_interval:Number($("enroll-interval").value),
      motion:$("enroll-motion").checked,cry:$("enroll-cry").checked,credentials
    },true);
    if(active!==session)return;
    $("enrollment-form").reset();
    cameras=await api("/api/cameras");
    if(active!==session)return;
    if(!selected)choose(result.camera_id);
    showStatus();refreshVPN();refreshManagement();
    text("enroll-error",result.warning||"Added "+result.camera_id+". Open Live view to confirm fresh video.");
  }catch(e){if(active===session)text("enroll-error",e instanceof SyntaxError?"Credential file is not valid JSON.":e.message);}
  finally{if(active===session){$("enroll-file").value="";enrollmentBusy=false;manageControls();}}
});
function recordingEstimate(){
  const interval=Number($("timelapse-interval").value),duration=Number($("timelapse-duration").value),fps=Number($("timelapse-fps").value);
  const frames=Math.ceil(duration/interval), valid=frames<=1440;
  text("timelapse-estimate",valid?"Up to "+frames+" frames • "+(frames/fps).toFixed(1)+" seconds playback":"Too many frames. Increase the capture interval or reduce duration (max 1,440 frames).");
  $("timelapse-start").disabled=!selected||!manageInfo?.admin||!manageInfo?.timelapses||recordBusy||!valid||recordingItems.some(r=>["recording","encoding"].includes(r.state));
}
for(const id of ["timelapse-interval","timelapse-duration","timelapse-fps"])$(id).addEventListener("change",recordingEstimate);
function renderRecordings(){
  const list=$("timelapse-list");list.replaceChildren();
  text("timelapse-camera",selected?"Camera: "+selected:"Select a camera");
  $("timelapse-empty").hidden=recordingItems.length!==0;
  for(const r of recordingItems){
    const row=document.createElement("div");row.className="recording-row";
    const left=document.createElement("div");
    left.append(vpnText("strong",time(r.started_at)),vpnText("small",r.frames+" frames · "+r.interval_seconds+"s interval · "+r.state+(r.skipped?" · "+r.skipped+" skipped":"")+(r.bytes?" · "+(r.bytes/1048576).toFixed(1)+" MB":"")));
    if(r.error)left.append(vpnText("small",r.error));
    const actions=document.createElement("div");actions.className="media-actions";
    if(r.state==="complete")actions.append(vpnButton("Play / download",()=>openRecording(r.id)));
    if(r.state==="recording")actions.append(vpnButton("Finish",()=>recordAction(r.id,"finish"),!!manageInfo?.admin&&!recordBusy));
    else if(r.state!=="encoding")actions.append(vpnButton("Delete",()=>{if(confirm("Delete this local timelapse permanently?"))recordAction(r.id,"delete");},!!manageInfo?.admin&&!recordBusy));
    row.append(left,actions);list.append(row);
  }
  recordingEstimate();
}
async function refreshTimelapses(){
  if(!token||!selected||currentView!=="timelapse")return;
  const active=session, cid=selected, gen=++recordingGeneration;
  try{
    const items=await api(endpoint("timelapses",cid),"GET",false,undefined,true);
    if(active===session&&cid===selected&&gen===recordingGeneration&&currentView==="timelapse"){recordingItems=items;renderRecordings();}
  }catch(e){if(active===session&&gen===recordingGeneration)text("timelapse-error",e.message);}
}
$("timelapse-refresh").addEventListener("click",()=>{text("timelapse-error","");refreshTimelapses();});
$("timelapse-form").addEventListener("submit",async e=>{
  e.preventDefault();if(recordBusy||!manageInfo?.admin||$("timelapse-start").disabled)return;
  const active=session,cid=selected;recordBusy=true;recordingEstimate();text("timelapse-error","");
  try{
    await api(endpoint("timelapses",cid),"POST",false,{interval_seconds:Number($("timelapse-interval").value),
      duration_seconds:Number($("timelapse-duration").value),fps:Number($("timelapse-fps").value)},true);
  }catch(e){if(active===session&&cid===selected)text("timelapse-error",e.message);}
  finally{if(active===session){recordBusy=false;refreshTimelapses();recordingEstimate();}}
});
async function recordAction(id,action){
  if(recordBusy||!manageInfo?.admin)return;
  const active=session,cid=selected;recordBusy=true;renderRecordings();
  try{
    await api(endpoint("timelapses",cid)+"/"+id+(action==="finish"?"/finish":""),action==="finish"?"POST":"DELETE",false,undefined,true);
    if(active===session&&action==="delete")closeRecording();
  }catch(e){if(active===session&&cid===selected)text("timelapse-error",e.message);}
  finally{if(active===session){recordBusy=false;refreshTimelapses();renderRecordings();}}
}
async function openRecording(id){
  closeRecording();
  const active=session,cid=selected,gen=recordingLoad;
  text("timelapse-error","Loading local MP4…");
  try{
    const r=await fetch(endpoint("timelapses",cid)+"/"+id+"/video",{headers:{Authorization:"Bearer "+token},cache:"no-store",credentials:"omit",signal:controller.signal});
    if(r.status===401){if(active===session)lock("Invalid or expired token.");return;}
    if(!r.ok||!r.headers.get("content-type")?.startsWith("video/mp4"))throw new Error("Recording unavailable");
    const blob=await r.blob();
    if(active!==session||cid!==selected||gen!==recordingLoad||currentView!=="timelapse")return;
    recordingURL=URL.createObjectURL(blob);
    $("timelapse-video").src=recordingURL;$("timelapse-download").href=recordingURL;
    $("timelapse-download").download=cid+"-"+id+".mp4";$("timelapse-preview").hidden=false;
    text("timelapse-error","");
  }catch(e){if(active===session&&gen===recordingLoad)text("timelapse-error","Unable to load recording.");}
}
$("timelapse-close").addEventListener("click",closeRecording);
