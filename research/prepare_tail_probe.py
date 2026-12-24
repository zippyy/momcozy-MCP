"""Prepare a private local copy of tuya-lan for diagnostic-only logging."""
from pathlib import Path
import shutil
import subprocess
import sys

root=Path(__file__).resolve().parents[1]/"lan"
if not (root/"go.mod").is_file():
    sys.exit("Bridge directory not found")
module="github.com/luukvisser/tuya-lan"
backup=root/"go.mod.pre-tail-probe"
if not backup.exists():
    shutil.copy2(root/"go.mod",backup)
subprocess.run(["go","mod","edit",f"-dropreplace={module}"],cwd=root,check=True)
original=Path(subprocess.check_output(["go","list","-m","-f","{{.Dir}}",module],cwd=root,text=True).strip())
if not (original/"media.go").is_file():
    sys.exit("Original tuya-lan source not found")
local=root/"tuya-lan-tail-probe"
if not local.exists():
    shutil.copytree(original,local)
    for p in local.rglob("*"):
        p.chmod(p.stat().st_mode|0o200)
    local.chmod(local.stat().st_mode|0o200)
s=(original/"media.go").read_text()
anchor="if n := int(out[len(out)-1]);"
if s.count(anchor)!=1:
    sys.exit("Unexpected library version; no source changed")
patch=r"""
    // Metadata only, using both observed media header offsets.
    // Do not modify the decrypted bytes or remove extra padding.
    if len(out) >= 1000 {
        for _, off := range []int{40, 48} {
            if out[off] == 0x62 && out[off+1] == 0x01 && out[off+2]&0x3f == 19 {
                hash := sha1.Sum(out[off+3:off+35])
                fmt.Printf("BM04-CAND %x %x %x %x %x\n",
                    hash, out[:off+3], out[len(out)-16:], data[:16], data[len(data)-16:])
            }
        }
    }
"""
(local/"media.go").write_text(s.replace(anchor,patch+"\n"+anchor,1)+'\nfunc init() { fmt.Println("BM04-TAIL-PROBE-V2 ACTIVE") }\n')
subprocess.run(["go","mod","edit",f"-replace={module}=./tuya-lan-tail-probe"],cwd=root,check=True)
print("Diagnostic library ready. Padding handling unchanged.")
