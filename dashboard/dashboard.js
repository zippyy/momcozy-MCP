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
  clearPhoto(); resetRegion(); resetLLM(); pill("connection", "Locked", "neutral");
  $("token").focus();
}
async function api(path, method = "GET", image = false, body = undefined) {
  const key = token, activeSession = session, signal = controller.signal;
  const headers = {Authorization:"Bearer " + key};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {method, headers, body:body === undefined ? undefined : JSON.stringify(body), cache:"no-store", credentials:"omit", signal});
  if (activeSession !== session) throw new Error("Session ended");
  if (response.status === 401) {
    lock("Invalid or expired token.");
    throw new Error("Authorization required");
  }
  if (!response.ok) throw new Error(response.status === 503 ? "Camera data unavailable" : "Request failed");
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
    const name = document.createElement("span"); name.className = "name"; name.textContent = c.camera_id;
    const state = document.createElement("span"); state.className = "small"; state.textContent = c.ready ? "Ready" : "Wait";
    button.append(dot, name, state);
    button.addEventListener("click", () => choose(c.camera_id));
    list.append(button);
  }
  const c = cameras.find(c => c.camera_id === selected);
  text("camera-title", selected || "No cameras");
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
    await Promise.all([history(), activityHistory(), llmStatus()]);
  } catch {
    if (current === session) {
      pill("connection", "Connection lost", "bad");
      text("connection-note", "Retrying camera status…");
      cameras = []; showStatus();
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
    showStatus(); statusTimer = setTimeout(refreshStatus, 8000);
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
