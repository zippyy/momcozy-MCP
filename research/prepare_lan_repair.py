#!/usr/bin/env python3
"""Install a narrow BM04 split-record join into a local tuya-lan v0.1.0 copy."""
import argparse
from pathlib import Path
import shutil
import subprocess

MODULE = "github.com/luukvisser/tuya-lan"
VERSION = "v0.1.0"

JOINER = r'''
package tuyalan

import (
    "encoding/binary"
    "fmt"
)

// BM04 sends a long video record one byte shorter than its declared length,
// followed by a separately sealed one-byte record on the same ordered KCP
// conversation. This candidate repair only handles the observed IDR FU shape.
// No padding byte or other synthetic data is inserted.
type bm04RecordJoiner struct {
    pending []byte
    joined uint64
}

func (j *bm04RecordJoiner) reset() {
    j.pending = nil
}

func bm04NeedsTail(msg []byte, sealedLen int) bool {
    if sealedLen != 1328 || len(msg) != 1300 {
        return false
    }
    if binary.LittleEndian.Uint32(msg[:4]) != CmdMediaVideo ||
        uint64(binary.LittleEndian.Uint32(msg[32:36])) + 36 != uint64(len(msg)+1) {
        return false
    }
    // Exact HEVC fragmentation-unit header observed on type-19 IDRs.
    return msg[48] == 0x62 && msg[49] == 0x01 &&
        msg[50]&0x3f == 19 && msg[50]&0xc0 != 0xc0
}

// push returns ready=false when holding a known incomplete record. Only the
// immediately following independently decrypted singleton may complete it.
// An intervening record, decryption error, or read error drops pending data.
func (j *bm04RecordJoiner) push(msg []byte, sealedLen int) ([]byte, bool) {
    if j.pending != nil {
        pending := j.pending
        j.reset()
        if sealedLen == 32 && len(msg) == 1 {
            joined := append(pending, msg[0])
            j.joined++
            if j.joined == 1 || j.joined % 200 == 0 {
                fmt.Printf("BM04-JOIN repaired_records=%d\n", j.joined)
            }
            return joined, true
        }
    }
    if bm04NeedsTail(msg, sealedLen) {
        j.pending = append(make([]byte, 0, len(msg)+1), msg...)
        return nil, false
    }
    return msg, true
}

func init() {
    fmt.Println("BM04-SPLIT-RECORD-REPAIR ACTIVE")
}
'''

GO_TEST = r'''
package tuyalan

import (
    "bytes"
    "encoding/binary"
    "testing"
)

func bm04TestFragment() []byte {
    p := make([]byte, 1300)
    binary.LittleEndian.PutUint32(p[:4], CmdMediaVideo)
    binary.LittleEndian.PutUint32(p[32:36], 1265)
    p[48], p[49], p[50] = 0x62, 0x01, 0x93
    for i := 51; i < len(p); i++ { p[i] = byte(i) }
    return p
}

func TestBM04JoinEveryByte(t *testing.T) {
    j := bm04RecordJoiner{}
    for i := 0; i < 256; i++ {
        p := bm04TestFragment()
        original := append([]byte(nil), p...)
        if data, ready := j.push(p, 1328); ready || data != nil { t.Fatal("incomplete record released") }
        p[51] ^= 0xff // prove buffered data is owned by the joiner
        data, ready := j.push([]byte{byte(i)}, 32)
        if !ready || !bytes.Equal(data, append(original, byte(i))) {
            t.Fatalf("joined record differs for byte %d", i)
        }
        cmd, _, long, payload, ok := mediaPayload(data)
        if !ok || !long || cmd != CmdMediaVideo || len(payload) != 1253 ||
            payload[len(payload)-1] != byte(i) || j.pending != nil {
            t.Fatalf("long media header not restored for byte %d", i)
        }
    }
}

func TestBM04JoinRejectsUnrelatedRecords(t *testing.T) {
    j := bm04RecordJoiner{}
    for _, mutate := range []func([]byte){
        func(p []byte) { binary.LittleEndian.PutUint32(p[:4], CmdMediaAudio) },
        func(p []byte) { binary.LittleEndian.PutUint32(p[32:36], 1264) },
        func(p []byte) { p[48] = 0x02 },
        func(p []byte) { p[50] = 0x81 },
    } {
        p := bm04TestFragment()
        mutate(p)
        data, ready := j.push(p, 1328)
        if !ready || !bytes.Equal(data,p) || j.pending != nil { t.Fatal("unrelated record modified") }
    }
    p := bm04TestFragment()
    j.push(p,1328)
    next := []byte{1,2}
    data,ready := j.push(next,32)
    if !ready || !bytes.Equal(data,next) || j.pending != nil { t.Fatal("intervening record not handled") }
    j.push(p,1328)
    j.reset()
    data,ready = j.push([]byte{99},32)
    if !ready || !bytes.Equal(data,[]byte{99}) || j.pending != nil { t.Fatal("reset retained pending data") }
}
'''

def patch_client(src):
    start = src.index("func (c *Client) readLoop(")
    end = src.find("\nfunc ", start + 1)
    if end < 0:
        end = len(src)
    body = src[start:end]
    replacements = [
        ("buf := make([]byte, maxKCPMessage)", "buf := make([]byte, maxKCPMessage)\n\tvar bm04Joiner bm04RecordJoiner"),
        ("n, err := stream.Read(buf)\n\t\tif err != nil {", "n, err := stream.Read(buf)\n\t\tif err != nil {\n\t\t\tbm04Joiner.reset()"),
        ("msg, err := open(aesKey, buf[:n])\n\t\tif err != nil {", "msg, err := open(aesKey, buf[:n])\n\t\tif err != nil {\n\t\t\tbm04Joiner.reset()"),
        ("cmd, ts, _, payload, ok := mediaPayload(msg)", "msg, ready := bm04Joiner.push(msg, n)\n\t\tif !ready {\n\t\t\tcontinue\n\t\t}\n\t\tcmd, ts, _, payload, ok := mediaPayload(msg)"),
    ]
    for old,new in replacements:
        if body.count(old)!=1:
            raise ValueError("Unexpected v0.1.0 readLoop layout at "+old.splitlines()[0])
        body=body.replace(old,new,1)
    return src[:start]+body+src[end:]

def prepare(root):
    root=root.expanduser().resolve()
    mod=root/"go.mod"
    if not mod.is_file():
        raise SystemExit("Bridge directory not found: "+str(root))
    old=mod.read_bytes()
    backup=root/"go.mod.pre-bm04-repair"
    if not backup.exists():
        backup.write_bytes(old)
    try:
        subprocess.run(["go","mod","edit",f"-dropreplace={MODULE}"],cwd=root,check=True)
        info=subprocess.check_output(["go","list","-m","-f","{{.Version}}\t{{.Dir}}",MODULE],cwd=root,text=True).strip().split("\t",1)
        if len(info)!=2 or info[0]!=VERSION:
            raise ValueError("This repair is pinned to "+VERSION)
        original=Path(info[1])
        source=original/"client.go"
        if not source.is_file():
            raise ValueError("Original source unavailable")
        patched=patch_client(source.read_text())
        local=root/"tuya-lan-bm04-repair"
        if not local.exists():
            shutil.copytree(original,local)
        for p in [local,*local.rglob("*")]:
            p.chmod(p.stat().st_mode|0o200)
        (local/"client.go").write_text(patched)
        (local/"bm04_record_join.go").write_text(JOINER.lstrip())
        (local/"bm04_record_join_test.go").write_text(GO_TEST.lstrip())
        subprocess.run(["gofmt","-w",str(local/"client.go"),str(local/"bm04_record_join.go"),str(local/"bm04_record_join_test.go")],cwd=root,check=True)
        subprocess.run(["go","mod","edit",f"-replace={MODULE}=./tuya-lan-bm04-repair"],cwd=root,check=True)
        print("BM04 candidate repair installed in a separate dependency copy.")
    except BaseException:
        mod.write_bytes(old)
        raise

def self_test():
    body="""func (c *Client) readLoop(ctx context.Context) {
\tbuf := make([]byte, maxKCPMessage)
\tfor {
\t\tn, err := stream.Read(buf)
\t\tif err != nil {
\t\t\tcontinue
\t\t}
\t\tmsg, err := open(aesKey, buf[:n])
\t\tif err != nil {
\t\t\tcontinue
\t\t}
\t\tcmd, ts, _, payload, ok := mediaPayload(msg)
\t}
}
func unrelated() {}
"""
    out=patch_client(body)
    assert out.count("bm04Joiner.reset()")==2
    assert out.count("bm04Joiner.push(msg, n)")==1
    assert out.count("var bm04Joiner bm04RecordJoiner")==1
    assert out.endswith("func unrelated() {}\n")
    try: patch_client(body.replace("stream.Read(buf)","stream.Read(other)"))
    except ValueError: pass
    else: raise AssertionError("unexpected source layout not rejected")
    print("Source-patch generation test passed. Run Go tests on target host.")

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bridge-dir",type=Path,default=Path.home()/"momcozy-mcp/momcozy-local")
    p.add_argument("--self-test",action="store_true")
    cfg=p.parse_args()
    if cfg.self_test: self_test()
    else: prepare(cfg.bridge_dir)
