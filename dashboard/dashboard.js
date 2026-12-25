"use strict";
const $ = id => document.getElementById(id);
let token = "", session = 0, selection = 0, selected = "", cameras = [];
let statusTimer = null, imageTimer = null, photoURL = "", statusBusy = false, imageBusy = false, detectBusy = false;
let controller = null;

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
  clearPhoto(); pill("connection", "Locked", "neutral");
  $("token").focus();
}
async function api(path, method = "GET", image = false) {
  const key = token, activeSession = session, signal = controller.signal;
  const response = await fetch(path, {method, headers:{Authorization:"Bearer " + key}, cache:"no-store", credentials:"omit", signal});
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
  showStatus(); history(); activityHistory();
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
    await Promise.all([history(), activityHistory()]);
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
