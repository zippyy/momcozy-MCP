#!/usr/bin/env python3
"""Private BM04 short-record diagnostic: prepare a local dependency probe or compare streams and print aggregate results only."""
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

# The private diagnostic runs on the owner's Mac. It changes only a local
# dependency copy and emits small packet metadata; never share its raw log.
import shutil
import subprocess

MODULE = "github.com/luukvisser/tuya-lan"
PATCH_STATE = r"""
    // Per-conversation state: correlate adjacent short messages to full IDR fragments.
    var bmHaveFull, bmHaveShort bool
    var bmHash [20]byte
    var bmTail [16]byte
    var bmShortRaw [32]byte
    var bmShortPlain [16]byte
    var bmShortLen int
"""
PATCH_READ = r"""
        // Diagnostics only. No media data, lengths or parsing are modified.
        if n == 32 && cap(msg) >= 16 {
            if bmHaveFull {
                var chained [16]byte
                if block, e := aes.NewCipher(aesKey); e == nil {
                    block.Decrypt(chained[:], buf[:16])
                    for i := range chained { chained[i] ^= bmTail[i] }
                }
                fmt.Printf("BM04-SHORT %x after %d %x %x %x\n",
                    bmHash, len(msg), buf[:32], msg[:16], chained[:])
            }
            copy(bmShortRaw[:], buf[:32])
            copy(bmShortPlain[:], msg[:16])
            bmShortLen = len(msg)
            bmHaveShort, bmHaveFull = true, false
        } else {
            off := -1
            if n == 1328 && len(msg) >= 83 {
                for _, k := range []int{40, 48} {
                    if msg[k] == 0x62 && msg[k+1] == 0x01 && msg[k+2]&0x3f == 19 {
                        off = k
                        break
                    }
                }
            }
            if off >= 0 {
                bmHash = sha1.Sum(msg[off+3:off+35])
                copy(bmTail[:], buf[n-16:n])
                if bmHaveShort {
                    fmt.Printf("BM04-SHORT %x before %d %x %x -\n",
                        bmHash, bmShortLen, bmShortRaw[:], bmShortPlain[:])
                }
                bmHaveFull = true
            } else {
                bmHaveFull = false
            }
            bmHaveShort = false
        }
"""

def patch_client(s):
    start = s.index("func (c *Client) readLoop(")
    end = s.find("\nfunc ", start+1)
    if end < 0: end = len(s)
    body=s[start:end]
    a="buf := make([]byte, maxKCPMessage)"
    b="cmd, ts, _, payload, ok := mediaPayload(msg)"
    if body.count(a)!=1 or body.count(b)!=1:
        raise ValueError("Unexpected client.go readLoop layout")
    body=body.replace(a,a+"\n"+PATCH_STATE,1).replace(b,PATCH_READ+"\n"+b,1)
    s=s[:start]+body+s[end:]
    for lib in ('crypto/aes','crypto/sha1'):
        if '"'+lib+'"' not in s:
            if 'import (' not in s: raise ValueError("Unexpected imports")
            s=s.replace('import (','import (\n    "'+lib+'"',1)
    if '"fmt"' not in s: raise ValueError("Expected fmt import")
    return s+'\nfunc init() { fmt.Println("BM04-SHORT-PROBE ACTIVE") }\n'

def prepare(root):
    root=root.expanduser().resolve()
    mod=root/"go.mod"
    if not mod.is_file(): raise SystemExit("Bridge directory not found: "+str(root))
    old=mod.read_bytes()
    backup=root/"go.mod.pre-short-probe"
    if not backup.exists(): backup.write_bytes(old)
    try:
        subprocess.run(["go","mod","edit",f"-dropreplace={MODULE}"],cwd=root,check=True)
        original=Path(subprocess.check_output(["go","list","-m","-f","{{.Dir}}",MODULE],cwd=root,text=True).strip())
        source=original/"client.go"
        if not source.is_file(): raise ValueError("Original client.go unavailable")
        patched=patch_client(source.read_text())
        local=root/"tuya-lan-short-probe"
        if not local.exists():
            shutil.copytree(original,local)
        for p in [local,*local.rglob("*")]:
            p.chmod(p.stat().st_mode|0o200)
        # Copy source from the original module, never patch a previously modified file.
        (local/"client.go").write_text(patched)
        subprocess.run(["gofmt","-w",str(local/"client.go")],cwd=root,check=True)
        subprocess.run(["go","mod","edit",f"-replace={MODULE}=./tuya-lan-short-probe"],cwd=root,check=True)
        print("Short-record diagnostic ready; media behavior unchanged.")
    except BaseException:
        mod.write_bytes(old)
        raise

def analyze_short_records(native, local, log_path):
    records={}
    with log_path.open(errors="replace") as f:
        for line in f:
            if "BM04-SHORT " not in line: continue
            fields=line.split("BM04-SHORT ",1)[1].split()
            if len(fields)!=6: continue
            digest,direction,length,raw,plain,chained=fields
            if direction not in ("before","after"): continue
            try:
                value=(int(length),bytes.fromhex(raw),bytes.fromhex(plain),b"" if chained=="-" else bytes.fromhex(chained))
            except ValueError: continue
            if len(value[1])!=32 or len(value[2])!=16: continue
            records[(digest,direction)]=value
    verified=0
    totals=Counter()
    lengths=Counter()
    hits=Counter()
    missing_values=Counter()
    for a in native:
        for b in local:
            if a[:64]!=b[:64]: continue
            for k in range((len(a)-2)//1250):
                original=a[2+k*1250:2+(k+1)*1250]
                lan=b[2+k*1249:2+(k+1)*1249]
                if lan != original[:-1]: continue
                verified+=1
                missing_values[original[-1]]+=1
                digest=hashlib.sha1(original[:32]).hexdigest()
                for direction in ("before","after"):
                    rec=records.get((digest,direction))
                    if rec is None: continue
                    size,*parts=rec
                    totals[direction]+=1
                    lengths[(direction,size)]+=1
                    for label,data in zip(("raw","decrypted","cbc_continuation"),parts):
                        for i,v in enumerate(data):
                            if v==original[-1]: hits[(direction,label,i)]+=1
    print("Unique adjacent short-record diagnostics:",len(records))
    print("Verified fragments missing one trailing byte:",verified)
    print("Distinct missing byte values:",len(missing_values))
    for direction in ("before","after"):
        total=totals[direction]
        print(f"Matched {direction} records: {total}")
        print(f"{direction} decrypted length histogram:", sorted((n,c) for (d,n),c in lengths.items() if d==direction))
        print(f"{direction} candidate positions (matches/total):")
        for (d,label,i),count in hits.most_common():
            if d!=direction: continue
            # Limit to top twelve for this direction.
            if sum(1 for (dd,_,_),cc in hits.items() if dd==direction and cc>count)>=12: continue
            print(f"  {label}[{i}]: {count}/{total}")
    return verified, totals, hits

def short_self_test():
    import random, tempfile
    rng=random.Random(23)
    chunks=[rng.randbytes(1250) for _ in range(8)]
    native=b"\x26\x01"+b"".join(chunks)+b"end"
    lan=b"\x26\x01"+b"".join(x[:-1] for x in chunks)+b"end"
    with tempfile.TemporaryDirectory() as d:
        p=Path(d)/"test.log"
        p.write_text("".join(
            "BM04-SHORT "+hashlib.sha1(x[:32]).hexdigest()+" after 1 "+
            rng.randbytes(32).hex()+" "+(x[-1:]+b"\x0f"*15).hex()+" "+
            rng.randbytes(16).hex()+"\n" for x in chunks))
        verified,totals,hits=analyze_short_records([native],[lan],p)
        assert verified==8 and totals["after"]==8 and hits[("after","decrypted",0)]==8
    mock='package tuyalan\nimport ("fmt")\nfunc (c *Client) readLoop(ctx context.Context) {\n buf := make([]byte, maxKCPMessage)\n cmd, ts, _, payload, ok := mediaPayload(msg)\n}\n'
    patched=patch_client(mock)
    assert patched.count('BM04-SHORT-PROBE ACTIVE')==1
    assert 'crypto/aes' in patched and 'crypto/sha1' in patched
    print("Short-record comparator and source-patch self-tests passed")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--seconds",type=int,default=24)
    p.add_argument("--device",default="emulator-5554")
    p.add_argument("--url",default="http://127.0.0.1:8765/video.hevc")
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--prepare",action="store_true")
    p.add_argument("--bridge-dir",type=Path,default=Path.home()/"momcozy-mcp/momcozy-local")
    p.add_argument("--packet-log",default=str(Path.home()/".config/momcozy-mcp/bm04-short-probe.log"))
    cfg=p.parse_args()
    if cfg.prepare:
        prepare(cfg.bridge_dir); return
    if cfg.self_test:
        self_test();short_self_test();return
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
    analyze_short_records(native,local,probe)

if __name__=="__main__":
    main()
