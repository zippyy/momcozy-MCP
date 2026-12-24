#!/usr/bin/env python3
"""Local BM04 stream MCP tools. No Momcozy credentials are read here.

The bridge listens on loopback only. The optional detector uses an explicitly
provided trusted COCO YOLO model on CPU. There is no remote inference call in
this script; snapshot results can nevertheless be forwarded by an MCP client.
"""
from __future__ import annotations
import io
import json
import os
import subprocess
import threading
import urllib.request
from pathlib import Path
from mcp.server.fastmcp import FastMCP, Image

mcp = FastMCP("Momcozy local camera")
PORT = int(os.environ.get("MOMCOZY_BRIDGE_PORT", "8765"))
if not 1 <= PORT <= 65535:
    raise ValueError("invalid MOMCOZY_BRIDGE_PORT")
BASE = f"http://127.0.0.1:{PORT}"
_model = None
_lock = threading.Lock()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def bridge_status():
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect()
    )
    try:
        with opener.open(BASE + "/status", timeout=3) as resp:
            data = json.loads(resp.read(65536))
        if not isinstance(data, dict):
            raise ValueError("invalid status")
        return data
    except (OSError, ValueError):
        raise RuntimeError("Local camera bridge unavailable") from None


def snapshot():
    st = bridge_status()
    if not st.get("connected"):
        raise RuntimeError("Local camera is not connected")
    codec = st.get("codec", "h264")
    if codec not in ("h264", "hevc"):
        raise RuntimeError("Unsupported video codec")
    fps = st.get("fps")
    if type(fps) is not int or not 1 <= fps <= 120:
        fps = 25
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-rw_timeout", "15000000", "-f", codec, "-framerate", str(fps),
        "-i", BASE + "/video." + codec,
        "-frames:v", "1", "-an", "-vf", "scale='min(1280,iw)':-2",
        "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=22, check=True)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("Could not decode camera snapshot; check FFmpeg and bridge") from None
    if not proc.stdout.startswith(b"\xff\xd8") or len(proc.stdout) > 4_000_000:
        raise RuntimeError("No valid JPEG snapshot received")
    return proc.stdout


@mcp.tool()
def get_local_camera_status() -> dict:
    """Read the local BM04 stream status, not a child-safety assessment."""
    try:
        return bridge_status()
    except RuntimeError as e:
        return {"error": str(e)}


@mcp.tool()
def get_snapshot() -> Image:
    """Return one live JPEG from the BM04. Invoke only when a picture is requested.

    A remote-model MCP client may send this picture beyond the local computer.
    """
    return Image(data=snapshot(), format="jpeg")


@mcp.tool()
def detect_person() -> dict:
    """Run optional on-device YOLO person detection on one live camera frame.

    Returns only counts, confidence, and bounding boxes. Not validated for
    infants, sleeping position, breathing, or medical/safety decisions.
    """
    global _model
    path = os.environ.get("MOMCOZY_PERSON_MODEL")
    if not path or not Path(path).expanduser().is_file():
        return {"error": "Set MOMCOZY_PERSON_MODEL to a trusted local COCO .pt model file."}
    model_path = Path(path).expanduser().resolve()
    if model_path.suffix.lower() != ".pt":
        return {"error": "This prototype accepts trusted local .pt models only."}
    try:
        from PIL import Image as PILImage
        from ultralytics import YOLO, settings
    except ImportError:
        return {"error": "Install optional ultralytics dependencies in the MCP venv."}
    try:
        jpg = snapshot()
        with _lock:
            if _model is None:
                settings.update({"sync": False})
                _model = YOLO(str(model_path))
            names = _model.names
            if isinstance(names, list):
                names = dict(enumerate(names))
            classes = [int(k) for k, v in names.items() if str(v).lower() == "person"]
            if not classes:
                return {"error": "Model has no person class."}
            frame = PILImage.open(io.BytesIO(jpg)).convert("RGB")
            result = _model.predict(source=frame, classes=classes,
                                    conf=0.35, device="cpu", verbose=False,
                                    save=False)[0]
            boxes = result.boxes
            items = []
            if boxes is not None:
                for conf, xy in zip(boxes.conf.cpu().tolist(),
                                    boxes.xyxyn.cpu().tolist()):
                    items.append({"confidence": round(float(conf), 3),
                                  "box_normalized": [round(float(v), 4) for v in xy]})
        return {"person_count": len(items), "detections": items,
                "warning": "General person detection only; not validated for infants or safety."}
    except RuntimeError as e:
        # Avoid disclosing model/stream details from third-party exceptions.
        return {"error": "Local snapshot or model inference failed."}
    except Exception:
        return {"error": "Local model inference failed."}


if __name__ == "__main__":
    mcp.run(transport="stdio")
