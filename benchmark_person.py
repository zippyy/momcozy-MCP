"""Opt-in benchmark: same camera frames in memory, model scores and timing only."""
import argparse
import json
import statistics
import time
from urllib.parse import quote

from docker_service import read_token, ID
from person_detection import Detector, MODELS
import os
import urllib.request
from docker_service import NoRedirect


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--camera", required=True)
    ap.add_argument("--samples", type=int, default=5)
    ap.add_argument("--imgsz", type=int, default=960)
    ap.add_argument("--confidence", type=float, default=.22)
    ap.add_argument("--expected", choices=("present","absent","unknown"), default="unknown",
                    help="Optional verified label applying to EVERY sampled frame")
    args = ap.parse_args()
    if not ID.fullmatch(args.camera) or not 1<=args.samples<=12 or not 320<=args.imgsz<=1280 or args.imgsz%32 or not .05<=args.confidence<=.9:
        ap.error("Invalid camera, samples (1–12), image size (320–1280 multiple of 32), or threshold")
    token=read_token().decode()
    port=int(os.getenv("MOMCOZY_PORT","8080"))
    base=f"http://127.0.0.1:{port}/api/cameras/{quote(args.camera,safe='')}"
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    def req(action, limit):
        q=urllib.request.Request(base+"/"+action,headers={"Authorization":"Bearer "+token})
        with opener.open(q, timeout=25) as response:
            data=response.read(limit+1)
            if len(data)>limit:
                raise RuntimeError("Response exceeded limit")
            return data
    region=json.loads(req("region",1024))["region"]
    frames=[]
    # Capture the same bounded sample set for all candidates, no media saved.
    for n in range(args.samples):
        jpg=req("snapshot",4_000_000)
        if not jpg.startswith(b"\xff\xd8") or not jpg.endswith(b"\xff\xd9"):
            raise RuntimeError("Invalid snapshot")
        frames.append(jpg)
        if n+1 < args.samples:
            time.sleep(1)
    report=[]
    for name in MODELS:
        d=Detector(f"/opt/models/{name}.onnx",args.confidence,args.imgsz)
        if not d.available():
            report.append({"model":name,"error":"Not installed"})
            continue
        try:
            d.infer(frames[0],region)  # warm-up is excluded
            results=[d.infer(jpg,region) for jpg in frames]
            positive=sum(r["person_count"]>0 for r in results)
            entry={"model":name,"frames":len(frames),"positive_frames":positive,
                   "mean_ms":round(statistics.mean(r["inference_ms"] for r in results),1),
                   "mean_top_score":round(statistics.mean(max((v["confidence"] for v in r["detections"]),default=0) for r in results),3)}
            if args.expected!="unknown":
                entry["correct_frames_for_supplied_label"]=positive if args.expected=="present" else len(frames)-positive
            report.append(entry)
        except Exception:
            report.append({"model":name,"error":"Local inference failed"})
        finally:
            del d
    frames.clear()
    print(json.dumps({"image_size":args.imgsz,"threshold":args.confidence,"expected":args.expected,
                      "region_enabled":region is not None,"results":report,
                      "note":"Positive frame counts alone do not measure accuracy. Samples and model outputs were not saved."},indent=2))


if __name__=="__main__":
    main()
