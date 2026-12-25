# Person detection quality

This feature estimates visible people in camera frames. It is not validated on infants, infrared nursery footage, sleep position, breathing or medical decisions. Keep the original baby monitor in use. A detected person is not proof of presence now, and a missed person is not evidence that a crib is empty.

## Install and select a model

Pull the latest main branch and rebuild the image once:

```sh
git pull --ff-only origin main
docker compose up -d --build
```

The default AI-enabled image downloads official model checkpoints at build time, exports three dynamic FP32 ONNX models, and checks that they can run CPU inference at two input sizes. The first build is larger and may take substantially longer. No camera samples are used in the build. We do not download models at runtime. The original PyTorch checkpoints remain available for compatibility.

| Model | Value for MOMCOZY_MODEL in .env |
|---|---|
| YOLO26 Medium (default) | /opt/models/yolo26m.onnx |
| YOLO26 Small (lower CPU use) | /opt/models/yolo26s.onnx |
| YOLO11 Nano (original baseline) | /opt/models/yolo11n.onnx |
| Existing PyTorch model | /opt/models/yolo11n.pt |

Set or update just the `MOMCOZY_MODEL` line in your existing `.env`; don't replace the UID/GID or other settings. Run `docker compose up -d --force-recreate` to switch between bundled models. There is no rebuild needed for subsequent switches. An explicitly configured older model is respected on upgrade. Linux amd64 and arm64 are the intended targets; Apple Silicon Docker uses CPU inference, not macOS Metal. Full Docker builds and hardware latency require validation on the target host.

Start with `confidence: 0.22`, `image_size: 960`, `low_light: true` under `person` in private `config/features.json`. Try a 2–5 second `detection_interval` in each camera entry in `config/cameras.json`. Existing settings are preserved. If processing time exceeds your requested interval, the worker will not run overlapping inference cycles. Consider the Small model or 640/768/960 pixels before increasing image size; the default 720p stream has limited source detail. False positives and missed detections need to be evaluated using actual examples.

## Crib regions

1. Unlock the dashboard at its existing authenticated address (default http://127.0.0.1:8080/).
2. Select the camera and refresh its snapshot.
3. Expand **Crib detection region**. Draw a rectangle over the crib or enter normalized percentage edges. Save the region. Remove it to return to full-frame analysis only.
4. Use **Detect now** or wait for the next scheduled result. The result shows the loaded model, inference milliseconds, and passes. Crop detections are remapped into full-frame normalized coordinates and merged with overlapping full-frame detections.

Regions are saved atomically as metadata in private `data/person-regions.json`, not the camera configuration. One region per camera; adjust it if the camera pans. Both whole-room and crop passes are run when a region is configured. If the target view has low contrast and misses, an optional additional contrast-enhanced pass is run (not a guaranteed infrared-specific model). The detection count reflects fresh model candidates after merging, not estimated occupancy. Short-lived per-camera IoU tracking associates boxes over successive analyses. The dashboard reports unmatched recently seen tracks separately; they are not counted as detected in the current frame. This lightweight association is not full ByteTrack or identity recognition.

The continuous decoder retains one recent JPEG in RAM whenever automatic inference is enabled with a model installed. It clears the frame when decoding stops. The snapshot method can fall back to a bounded one-shot decoder while the continuous stream warms up. No footage or audio is written to disk by this feature. Existing activity events, MQTT, notification and MCP behavior is unchanged; a null state denotes unavailable.

## Compare models with real camera frames (opt-in)

Run after the service starts:

```sh
docker compose exec -T momcozy python /app/benchmark_person.py --camera nursery --samples 5 --imgsz 960 --confidence 0.22
```

The tool obtains the same bounded set of authenticated snapshots for each model, excludes one warm-up run, and reports positive-frame count, mean top score and mean inference milliseconds. It does not upload or save snapshots or trigger detection events. The live service may also be processing, so timings are representative of a loaded host rather than isolated hardware. Positive-frame counts alone do not measure accuracy.

For a set of frames you have personally verified are all occupied (or all unoccupied), add `--expected present` (or `--expected absent`). Test several independent sets: daytime, night vision, partial views and empty crib. Manually verify the expected label covers every sampled frame. Compare misses, false positives and latency; select the model and threshold that perform best in your actual room. No benchmark assumes medical or safety accuracy.

## Further training (not included with the pre-trained models)

An infant-specific fine-tuned model requires appropriately authorized and labeled local examples. Prepare a private YOLO-format dataset, labeled `person`, split by separate sessions into training, validation and test sets. Include empty and occupied crib scenes, night/day, adults, different positions and viewpoints. Do not share private footage in issues, commit it, or upload it to a third-party training service. Transfer learning from YOLO26 Small or Medium is a possible next step once that dataset exists. Train on suitable local hardware, evaluate ages/poses/lighting separately, then export a locally validated checkpoint to ONNX. The runtime supports a local trusted model path; custom weights can be placed under `data/models/` and selected with `MOMCOZY_MODEL=/data/models/your-model.onnx`. Only load trusted model files. Review the applicable model/software licensing before redistribution (official Ultralytics code and models are AGPL or commercially licensed).

References: [YOLO26](https://docs.ultralytics.com/models/yolo26/), [ONNX export](https://docs.ultralytics.com/integrations/onnx/), [training](https://docs.ultralytics.com/modes/train/).
