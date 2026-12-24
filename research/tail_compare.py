#!/usr/bin/env python3
"""Compare local compressed BM04 keyframes; never save or upload video."""
import argparse
import re
import threading
import time
import urllib.request
import hashlib
from pathlib import Path
from collections import Counter

START = re.compile(rb"\x00\x00\x00\x01|\x00\x00\x01")
MAX_BYTES = 12 * 1024 * 1024
JS = r"""
'use strict';
const av = Process.getModuleByName('libavcodec.so');
const addr = av.findExportByName('avcodec_send_packet');
if (!addr || Process.pointerSize !== 8) {
  send({kind:'error', message:'Unsupported decoder or architecture'});
} else {
  let sent = 0;
  Interceptor.attach(addr, {
    onEnter(args) {
      if (sent >= 16) return;
      try {
        const pkt = args[1];
        if (pkt.isNull()) return;
        const p = pkt.add(24).readPointer();
        const sz = pkt.add(32).readS32();
        if (p.isNull() || sz < 1000 || sz > 4000000) return;
        const head = new Uint8Array(p.readByteArray(5));
        if (head[0] !== 0 || head[1] !== 0 ||
            (head[2] !== 1 && !(head[2] === 0 && head[3] === 1))) return;
        const raw = p.readByteArray(sz);
        const b = new Uint8Array(raw);
        for(let i=0;i<b.length-4;i++) {
          if(b[i]!==0 || b[i+1]!==0) continue;
          let k = -1;
          if(b[i+2]===1) k=i+3;
          else if(b[i+2]===0 && b[i+3]===1) k=i+4;
          if(k<0) continue;
          const t=(b[k]>>1)&63;
          if(t>=16 && t<=21) {
            sent++;
            send({kind:'idr'},raw);
            break;
          }
          i=k;
        }
      } catch(e) {}
    }
  });
  send({kind:'ready'});
}
"""

def split_nals(data, complete=True):
    starts = list(START.finditer(data))
    for i, m in enumerate(starts):
        if i + 1 >= len(starts) and not complete:
            break
        end = starts[i+1].start() if i+1 < len(starts) else len(data)
        nal = data[m.end():end]
        if len(nal) >= 2:
            yield (nal[0] >> 1) & 63, nal

def common(a, b):
    return next((i for i, (x, y) in enumerate(zip(a,b)) if x != y),min(len(a),len(b)))

def compare(a, b):
    # a = official app; b = bridge. Only metadata is printed.
    p = common(a,b)
    result = {"native_bytes":len(a),"bridge_bytes":len(b),"common_prefix":p}
    if a == b:
        result["result"]="identical"
        return result
    result["result"]="different"
    for d in range(1,17):
        if p+d+24 <= len(a) and p+24 <= len(b) and a[p+d:p+d+24] == b[p:p+24]:
            result["bridge_missing_bytes_at_first_difference"]=d
            break
        if p+24 <= len(a) and p+d+24 <= len(b) and a[p:p+24] == b[p+d:p+d+24]:
            result["bridge_extra_bytes_at_first_difference"]=d
            break
    return result

def self_test():
    import random
    rng=random.Random(43)
    a=b"\x26\x01"+rng.randbytes(3200)
    b=a[:1251]+a[1252:]
    assert compare(a,b)["bridge_missing_bytes_at_first_difference"]==1
    assert compare(a,a)["result"]=="identical"
    assert compare(a,a[:1251]+b"x"+a[1251:])["bridge_extra_bytes_at_first_difference"]==1
    raw=b"\0\0\0\1"+a+b"\0\0\1\x02\x01abc"
    assert list(split_nals(raw,False))==[(19,a)]
    print("Comparison self-test passed")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--seconds",type=int,default=24)
    p.add_argument("--device",default="emulator-5554")
    p.add_argument("--url",default="http://127.0.0.1:8765/video.hevc")
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--packet-log",default=str(Path.home()/".config/momcozy-mcp/bm04-tail-probe.log"))
    cfg=p.parse_args()
    if cfg.self_test:
        self_test();return
    if not 5<=cfg.seconds<=45:
        p.error("seconds must be in 5..45")
    if cfg.url != "http://127.0.0.1:8765/video.hevc":
        p.error("only the local bridge endpoint is supported")
    import frida
    dev=frida.get_device(cfg.device,timeout=10)
    app=next((a for a in dev.enumerate_applications() if a.identifier=="com.lute.momcozy" and a.pid),None)
    if not app:
        raise SystemExit("Open Momcozy on the emulator first.")
    native=[]
    bridge=bytearray()
    errors=[]
    ready=threading.Event()
    finish=threading.Event()
    def message(msg,data):
        if msg["type"]=="send":
            kind=msg["payload"]["kind"]
            if kind=="ready":
                ready.set()
            elif kind=="idr" and data:
                for typ,nal in split_nals(data):
                    if 16<=typ<=21 and len(native)<16: native.append(nal)
            elif kind=="error":
                errors.append("Native decoder hook unavailable")
                ready.set()
        elif msg["type"]=="error":
            errors.append("Native probe script failed (check that camera is open)")
            ready.set()
    def reader():
        try:
            with urllib.request.urlopen(cfg.url,timeout=6) as r:
                while not finish.is_set() and len(bridge)<MAX_BYTES:
                    chunk=r.read1(min(65536,MAX_BYTES-len(bridge)))
                    if not chunk: break
                    bridge.extend(chunk)
        except Exception as e:
            errors.append("Bridge read: "+type(e).__name__)
    session=dev.attach(app.pid)
    script=session.create_script(JS)
    script.on("message",message)
    thread=None
    try:
        script.load()
        if not ready.wait(8) or errors:
            raise SystemExit("; ".join(errors) or "Decoder hook did not initialize")
        print("Capturing keyframes in memory for",cfg.seconds,"seconds. Keep the camera open.",flush=True)
        thread=threading.Thread(target=reader,daemon=True)
        thread.start()
        time.sleep(cfg.seconds)
    finally:
        finish.set()
        if thread: thread.join(7)
        try:script.unload()
        except Exception:pass
        session.detach()
    local=[nal for t,nal in split_nals(bytes(bridge),False) if 16<=t<=21]
    print("Native IDRs:",len(native))
    print("Bridge IDRs:",len(local))
    print("Bridge bytes:",len(bridge))
    print("Native IDR lengths:",[len(a) for a in native])
    print("Bridge IDR lengths:",[len(a) for a in local])
    for err in errors: print(err)
    found=0
    best=0
    for a in native:
        for b in local:
            if a[:64]==b[:64]:
                print("Matched keyframe:",compare(a,b))
                found+=1
            elif len(a)>64 and len(b)>64:
                best=max(best,common(a[:64],b[:64]))
    print("Matching IDRs:",found)
    if not found:
        print("Longest unmatched prefix:",best)
        print("No identical frame prefix. Sessions may use different encoder output or not overlap; no byte-loss conclusion.")
    print("No footage saved or uploaded by the comparator.")
    probe=Path(cfg.packet_log)
    if not probe.is_file():
        print("Packet diagnostic log not found."); return
    # Each record contains a hash of the first 32 fragment data bytes,
    # decrypted headers, 16 tail bytes and the IV / encrypted tail.
    records={}
    for line in probe.read_text(errors="replace").splitlines():
        if "BM04-CAND " not in line: continue
        fields=line.split("BM04-CAND ",1)[1].split()
        if len(fields)!=5: continue
        try:
            records[fields[0]]=tuple(bytes.fromhex(x) for x in fields[1:])
        except ValueError: continue
    print("Unique fragment metadata records:",len(records))
    match_count=0
    verified_missing=0
    hist=Counter()
    matches=Counter()
    labels=["decrypted_header","decrypted_tail","iv","ciphertext_tail"]
    for a in native:
        for b in local:
            if a[:64]!=b[:64]: continue
            n=(len(a)-2)//1250
            for k in range(n):
                original=a[2+k*1250:2+(k+1)*1250]
                lan=b[2+k*1249:2+(k+1)*1249]
                if lan != original[:-1]: continue
                verified_missing+=1
                digest=hashlib.sha1(original[:32]).hexdigest()
                fields=records.get(digest)
                if not fields: continue
                match_count+=1
                missing=original[-1]
                hist[missing]+=1
                for label,field in zip(labels,fields):
                    for i,v in enumerate(field):
                        if v==missing: matches[(label,i)]+=1
    print("Verified fragments missing exactly their last byte:",verified_missing)
    print("Matched missing-byte metadata records:",match_count)
    print("Distinct missing byte values:",len(hist))
    print("Missing byte equal to 0x0c:",hist[12])
    if match_count:
        print("Candidate byte positions (matches/total):")
        for (label,i),n in matches.most_common(12):
            print(f"  {label}[{i}]: {n}/{match_count}")
    else:
        print("No matching candidate records. Check the diagnostic bridge is running.")

if __name__=="__main__":
    main()
