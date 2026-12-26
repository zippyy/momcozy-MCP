"use strict";
const platformPath=(action,id=selected)=>"/api/platform/cameras/"+encodeURIComponent(id)+"/"+action;
let hq=null, clipURL="", clipAbort=null, clipItems=[], clipLoaded="", inventory=[], invLoaded=false, platformBusy=false, controlBusy=false, platformSeq=0;
window.hqActive=()=>!!hq;
function closeHQ(resume=false){
  const old=hq; hq=null;
  if(old){old.abort.abort();URL.revokeObjectURL(old.url);}
  const v=$("hq-video");v.pause();v.removeAttribute("src");v.load();$("hq-player").hidden=true;
  if(resume)syncLive();
}
function closeClip(){
  clipAbort?.abort();clipAbort=null;
  const v=$("clip-video");v.pause();v.removeAttribute("src");v.load();
  if(clipURL)URL.revokeObjectURL(clipURL);clipURL="";
  $("clip-preview").hidden=true;$("clip-download").removeAttribute("href");
}
window.platformClose=()=>{
  closeHQ();closeClip();platformSeq++;platformBusy=false;clipLoaded="";invLoaded=false;
  clipItems=[];inventory=[];$("clip-list").replaceChildren();$("temp-history").replaceChildren();
  $("inventory-id").replaceChildren();$("inventory-form").reset();$("clip-form").reset();
  $("ptz-actions").replaceChildren();$("night-actions").replaceChildren();
  text("temp-value","—");text("temp-time","Not available");text("telemetry-state","");
  text("clip-error","");text("control-status","");text("inventory-status","");text("host-status","");
};
function waitEvent(target,name,signal){
  return new Promise((resolve,reject)=>{
    if(signal.aborted){reject(new Error("Cancelled"));return;}
    const clean=()=>{target.removeEventListener(name,ok);target.removeEventListener("error",fail);signal.removeEventListener("abort",fail);clearTimeout(timer);};
    const ok=()=>{clean();resolve();},fail=()=>{clean();reject(new Error("Media interrupted"));};
    const timer=setTimeout(fail,25000);
    target.addEventListener(name,ok,{once:true});target.addEventListener("error",fail,{once:true});signal.addEventListener("abort",fail,{once:true});
  });
}
window.openHQ=async(id,audio)=>{
  closeHQ();
  const MS=window.MediaSource;
  if(!MS){text("hq-status","This browser does not support full-quality playback.");$("hq-player").hidden=false;return;}
  const active=session, abort=new AbortController(), ms=new MS(),url=URL.createObjectURL(ms);
  const job={abort,url};hq=job;stopLive();
  const v=$("hq-video");v.src=url;v.muted=true;$("hq-player").hidden=false;
  text("hq-title",(cameras.find(c=>c.camera_id===id)?.label||id)+" — live");
  text("hq-status",audio?"Connecting video and audio. Unmute to listen.":"Connecting video…");
  $("hq-pip").disabled=!document.pictureInPictureEnabled;
  try{
    const opened=waitEvent(ms,"sourceopen",abort.signal);
    await opened;
    const response=await fetch(platformPath(audio?"live-stream-audio":"live-stream",id),{headers:{Authorization:"Bearer "+token},credentials:"omit",cache:"no-store",signal:abort.signal});
    if(response.status===401){if(active===session)lock("Invalid or expired token.");return;}
    if(!response.ok||!response.body)throw new Error("Full-quality stream unavailable.");
    const codec=response.headers.get("X-Momcozy-Codec");
    const mime='video/mp4; codecs="'+codec+'"';
    if(!codec||!MS.isTypeSupported(mime))throw new Error("This browser cannot decode the stream; use the preview grid.");
    const sb=ms.addSourceBuffer(mime), reader=response.body.getReader();
    let started=false;
    while(hq===job&&!abort.signal.aborted){
      const {done,value}=await reader.read();if(done)break;
      sb.appendBuffer(value);await waitEvent(sb,"updateend",abort.signal);
      if(sb.buffered.length){
        const end=sb.buffered.end(sb.buffered.length-1);
        if(!started&&end>0.5){started=true;v.currentTime=Math.max(sb.buffered.start(0),end-1);v.play().catch(()=>{});text("hq-status",audio?"Live • unmute to listen":"Live");}
        if(started&&end-v.currentTime>6&&!v.paused)v.currentTime=end-1;
        if(end-sb.buffered.start(0)>20){sb.remove(sb.buffered.start(0),end-12);await waitEvent(sb,"updateend",abort.signal);}
      }
    }
    if(hq===job)throw new Error("Stream ended. Reopen the camera to reconnect.");
  }catch(e){if(hq===job){closeHQ(true);$("hq-player").hidden=false;text("hq-status",e.message||"Full-quality stream unavailable.");}}
};
$("hq-stop").onclick=()=>closeHQ(true);
$("hq-fullscreen").onclick=()=>{const v=$("hq-video");if(v.requestFullscreen)v.requestFullscreen().catch(()=>{});else v.webkitEnterFullscreen?.();};
$("hq-pip").onclick=()=>{$("hq-video").requestPictureInPicture?.().catch(()=>{});};
$("clip-close").onclick=closeClip;
function renderClips(){
  const rows=clipItems.filter(v=>!$("clip-filter").value||v.kind===$("clip-filter").value);
  const list=$("clip-list");list.replaceChildren();$("clip-empty").hidden=rows.length>0;
  for(const r of rows){
    const row=document.createElement("div");row.className="recording-row";
    const label=document.createElement("div");label.append(vpnText("strong",time(r.started_at)+" — "+r.kind),vpnText("p",(r.events||[]).join(", ")+" · "+(r.bytes/1048576).toFixed(1)+" MiB","small muted"));
    row.append(label,vpnButton("Play",()=>openClip(r.id)),vpnButton("Delete",async()=>{
      if(!confirm("Delete this local recording?"))return;
      try{await api(platformPath("recordings/"+r.id),"DELETE",false,undefined,true);closeClip();await window.platformRefresh(false);}catch(e){text("clip-error",e.message);}
    },!!manageInfo?.admin));list.append(row);
  }
}
async function openClip(id){
  closeClip();const cid=selected,active=session,abort=new AbortController();clipAbort=abort;
  text("clip-error","Loading clip…");
  try{
    const r=await fetch(platformPath("recordings/"+id+"/video",cid),{headers:{Authorization:"Bearer "+token},signal:abort.signal,credentials:"omit",cache:"no-store"});
    if(r.status===401){if(active===session)lock("Invalid or expired token.");return;}
    if(!r.ok)throw new Error("Recording unavailable");
    const blob=await r.blob();
    if(clipAbort!==abort||selected!==cid||active!==session||currentView!=="recordings")return;
    clipURL=URL.createObjectURL(blob);$("clip-video").src=clipURL;$("clip-download").href=clipURL;$("clip-download").download=cid+"-"+id+".mp4";$("clip-preview").hidden=false;text("clip-error","");
  }catch(e){if(clipAbort===abort)text("clip-error",e.message);}
}
$("clip-filter").onchange=renderClips;
window.platformAdmin=()=>{
  $("clip-save").disabled=!manageInfo?.admin||!clipLoaded;
  $("inventory-save").disabled=!manageInfo?.admin||!invLoaded||!inventory.length;
};
function num(id){return Number($(id).value);}
$("clip-form").onsubmit=async(e)=>{
  e.preventDefault();const cid=selected;
  const kinds=["motion","cry","person"].filter(k=>$("clip-"+k).checked);
  if(!kinds.length){text("clip-error","Select at least one event type.");return;}
  const profile=$("clip-verify").value,mode=$("clip-verify-mode").value;
  if(profile&&!confirm(mode==="vision"?"Allow repeated camera image and metadata uploads to this provider on selected events?":"Allow repeated detection metadata uploads to this provider on selected events?"))return;
  const schedule=$("clip-schedule").value?{utc_time:$("clip-schedule").value,interval_seconds:num("clip-tl-interval"),duration_seconds:num("clip-tl-duration")*60,fps:15}:null;
  try{
    await api(platformPath("recordings",cid),"PUT",false,{mode:$("clip-mode").value,audio:$("clip-audio").checked,events:kinds,pre_seconds:num("clip-pre"),post_seconds:num("clip-post"),retention_hours:num("clip-retention"),timelapse_retention_hours:num("clip-tl-retention"),schedule,verify:profile?{profile,mode}:null},true);
    if(selected===cid){text("clip-error","Saved. Recording workers apply the policy shortly.");await window.platformRefresh(true);}
  }catch(e){text("clip-error",e.message);}
};
async function control(action,value){
  if(controlBusy||!manageInfo?.admin)return;
  controlBusy=true;const cid=selected,active=session;
  try{const r=await api(platformPath("control",cid),"POST",false,{action,value},true);if(active===session&&selected===cid)text("control-status",r.note);}
  catch(e){if(active===session&&selected===cid)text("control-status",e.message);}
  finally{controlBusy=false;}
}
function inventoryForm(){
  const v=inventory.find(c=>c.id===$("inventory-id").value);if(!v)return;
  for(const [key,id] of Object.entries({label:"label",ip:"ip",interval:"interval",person_confidence:"person",motion_threshold:"motion-threshold",cry_confidence:"cry-confidence"}))$("inventory-"+id).value=v[key];
  for(const k of ["enabled","motion","cry"])$("inventory-"+k).checked=v[k];
  text("inventory-status",v.restart_required?"Changes saved; restart Momcozy to apply.":"");
}
$("inventory-id").onchange=inventoryForm;
$("inventory-form").onsubmit=async(e)=>{
  e.preventDefault();const id=$("inventory-id").value;
  try{await api("/api/platform/inventory/"+encodeURIComponent(id),"PUT",false,{label:$("inventory-label").value,ip:$("inventory-ip").value,interval:num("inventory-interval"),person_confidence:num("inventory-person"),motion_threshold:num("inventory-motion-threshold"),cry_confidence:num("inventory-cry-confidence"),enabled:$("inventory-enabled").checked,motion:$("inventory-motion").checked,cry:$("inventory-cry").checked},true);invLoaded=false;await window.platformRefresh(true);}
  catch(e){text("inventory-status",e.message);}
};
window.platformRefresh=async(force=false)=>{
  if(!token||platformBusy||!["recordings","settings"].includes(currentView))return;
  const seq=++platformSeq,active=session,cid=selected,view=currentView;platformBusy=true;
  const valid=()=>seq===platformSeq&&active===session&&cid===selected&&view===currentView;
  try{
    if(view==="recordings"&&cid){
      const info=await api(platformPath("recordings",cid),"GET",false,undefined,true);if(!valid())return;
      if(force||clipLoaded!==cid){
        const profiles=await api(endpoint("llm",cid));if(!valid())return;
        const opts=$("clip-verify");opts.replaceChildren(new Option("Disabled",""));
        for(const p of profiles.profiles||[])opts.append(new Option(p.id+(p.vision?" (vision)":""),p.id));
        const s=info.settings;
        $("clip-mode").value=s.mode;$("clip-audio").checked=s.audio;
        $("clip-pre").value=s.pre_seconds;$("clip-post").value=s.post_seconds;$("clip-retention").value=s.retention_hours; $("clip-tl-retention").value=s.timelapse_retention_hours||0;
        for(const k of ["motion","cry","person"])$("clip-"+k).checked=s.events.includes(k);
        $("clip-schedule").value=s.schedule?.utc_time||"";$("clip-tl-interval").value=s.schedule?.interval_seconds||30;$("clip-tl-duration").value=(s.schedule?.duration_seconds||3600)/60;
        $("clip-verify").value=s.verify?.profile||"";$("clip-verify-mode").value=s.verify?.mode||"metadata";clipLoaded=cid;
      }
      text("clips-camera",cid);text("clip-health",info.health.state+" • buffer "+info.health.buffer_seconds+" seconds"+(info.verification?" • Latest verification: "+(info.verification.summary||info.verification.observation||"available in AI analysis"):""));
      clipItems=info.clips;renderClips();
    }else if(view==="settings"){
      const host=await api("/api/platform","GET",false,undefined,true);if(!valid())return;
      text("host-status",(host.disk_free_bytes/1073741824).toFixed(1)+" GiB free of "+(host.disk_total_bytes/1073741824).toFixed(1)+" GiB · "+host.camera_count+" active cameras · load "+(host.cpu_load||[]).map(n=>n.toFixed(2)).join(" / "));
      if(cid){
        const t=await api(platformPath("telemetry",cid),"GET",false,undefined,true);if(!valid())return;
        text("telemetry-state",cid+" — "+(t.error||(t.configured?"Authorized project":"Not configured")));
        text("temp-value",t.temperature?t.temperature.fahrenheit+" °F / "+t.temperature.celsius+" °C":"—");
        text("temp-time",t.temperature?"Retrieved "+time(t.temperature.retrieved_at):"Not available");
        const ptz=$("ptz-actions");ptz.replaceChildren();
        for(const v of ["up","left","right","down","stop"])if((t.ptz||[]).includes(v)||v==="stop"&&t.ptz?.length)ptz.append(vpnButton(v[0].toUpperCase()+v.slice(1),()=>control("ptz",v),host.admin));
        const night=$("night-actions");night.replaceChildren();
        for(const v of t.night_vision||[])night.append(vpnButton("Night: "+v,()=>control("night_vision",v),host.admin));
        if(force){const hist=await api(platformPath("temperature-history",cid));if(!valid())return;const table=$("temp-history");table.replaceChildren();for(const r of hist){const tr=document.createElement("tr");for(const x of [time(r.retrieved_at),r.fahrenheit,r.celsius])tr.append(vpnText("td",String(x)));table.append(tr);}}
      }
      if(host.admin&&(force||!invLoaded)){
        inventory=await api("/api/platform/inventory","GET",false,undefined,true);if(!valid())return;
        const field=$("inventory-id"),prev=field.value||cid;field.replaceChildren(...inventory.map(v=>new Option(v.id+(v.enabled?"":" (disabled)"),v.id)));if(inventory.some(v=>v.id===prev))field.value=prev;invLoaded=true;inventoryForm();
      }
    }
    window.platformAdmin();
  }catch(e){if(valid())text(view==="recordings"?"clip-error":"inventory-status",e.message);}
  finally{if(seq===platformSeq)platformBusy=false;}
};
$("clips-refresh").onclick=()=>window.platformRefresh(true);
$("platform-refresh").onclick=()=>window.platformRefresh(true);
