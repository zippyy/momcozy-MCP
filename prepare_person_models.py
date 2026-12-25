"""Build-time only: fetch official weights and export portable CPU models."""
import os
from pathlib import Path
from PIL import Image
from ultralytics import YOLO, settings
MODELS = ('yolo11n', 'yolo26s', 'yolo26m')


def main():
    os.umask(0o022)
    settings.update({"sync":False})
    root = Path("/opt/models")
    root.mkdir(parents=True, exist_ok=True)
    os.chdir(root)
    for name in MODELS:
        source = root / (name + ".pt")
        model = YOLO(str(source), task="detect")
        model.export(format="onnx", imgsz=640, dynamic=True, simplify=False,
                     opset=17, batch=1, device="cpu", nms=False)
        target = source.with_suffix(".onnx")
        if not target.is_file() or target.stat().st_size < 100_000 or not source.is_file():
            raise RuntimeError("Model download/export failed: " + name)
        model = YOLO(str(target), task="detect")
        # Verify dynamic input size and locally runnable ONNX metadata/classes.
        for size in (320, 960):
            result = model.predict(Image.new("RGB",(128,72)), imgsz=size, rect=False,
                                   device="cpu", verbose=False, save=False)[0]
            if not any(str(v).lower()=="person" for v in result.names.values()):
                raise RuntimeError("Missing person class: " + name)
        target.chmod(0o644)
        source.chmod(0o644)
    root.chmod(0o755)


if __name__ == "__main__":
    main()
