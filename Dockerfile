# syntax=docker/dockerfile:1
FROM golang:1.26.2-bookworm AS bridge
RUN apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
WORKDIR /src/lan
COPY lan/go.mod ./
RUN go mod download github.com/luukvisser/tuya-lan
COPY lan/main.go lan/main_test.go ./
COPY research/prepare_lan_repair.py /src/prepare_lan_repair.py
RUN python3 /src/prepare_lan_repair.py --self-test && \
    python3 /src/prepare_lan_repair.py --bridge-dir /src/lan && \
    go mod tidy && \
    go test github.com/luukvisser/tuya-lan -run '^TestBM04' -v && \
    go test ./... && \
    CGO_ENABLED=0 go build -trimpath -o /out/bm04-lan .

FROM python:3.12-slim-bookworm
ARG INSTALL_AI=1
ARG INSTALL_CRY=1
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 \
    HOME=/data YOLO_CONFIG_DIR=/data/ultralytics \
    MOMCOZY_MODEL=/opt/models/yolo26m.onnx OMP_NUM_THREADS=2 MKL_NUM_THREADS=2
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg libgl1 libglib2.0-0 ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --chmod=0644 requirements.txt requirements-ai.txt prepare_person_models.py ./
RUN pip install -r requirements.txt && \
    if [ "$INSTALL_AI" = "1" ]; then \
      pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision && \
      pip install -r requirements-ai.txt && \
      YOLO_CONFIG_DIR=/tmp/yolo-build python /app/prepare_person_models.py; \
    fi
COPY --from=bridge --chmod=0755 /out/bm04-lan /usr/local/bin/bm04-lan
# A host checkout may have umask 077. Normalize only public image code,
# not mounted camera credentials, and test with the unprivileged image user.
COPY --chmod=0644 requirements-events.txt requirements-cry.txt camera_events.py ./
RUN pip install -r requirements-events.txt && \
    if [ "$INSTALL_CRY" = "1" ]; then \
      pip install -r requirements-cry.txt && python camera_events.py; \
    fi && \
    if [ "$INSTALL_AI" = "1" ]; then YOLO_CONFIG_DIR=/tmp/yolo-build python -c "import torch, cv2, ultralytics"; fi
COPY --chmod=0644 camera_mobile.py test_camera_mobile.py camera_streams.py camera_recordings.py camera_telemetry.py camera_inventory.py test_camera_platform.py camera_media.py test_camera_media.py docker_service.py person_detection.py test_docker_service.py test_camera_events.py test_person_detection.py benchmark_person.py llm_inference.py llm_catalog.py test_llm_inference.py test_llm_catalog.py vpn_access.py test_vpn_access.py vpn_panel.py test_vpn_panel.py test_camera_routes.py ./
RUN mkdir -p /app/vpn && chmod 0755 /app/vpn
COPY --chmod=0644 vpn/vpn_agent.py vpn/route_agent.py /app/vpn/
RUN mkdir -p /app/dashboard && chmod 0755 /app/dashboard
COPY --chmod=0644 dashboard/index.html dashboard/dashboard.css dashboard/dashboard.js dashboard/platform.js dashboard/manifest.webmanifest dashboard/app-icon.png dashboard/app-icon-large.png /app/dashboard/
RUN mkdir -p /config /data && chmod 755 /app /data
USER 1000:1000
RUN test -r /app/docker_service.py && test -x /usr/local/bin/bm04-lan && \
    python -m unittest -v test_docker_service test_camera_events test_person_detection test_llm_inference test_llm_catalog test_vpn_access test_vpn_panel test_camera_routes test_camera_media test_camera_platform test_camera_mobile && \
    if [ "$INSTALL_AI" = "1" ]; then test -r /opt/models/yolo11n.onnx && test -r /opt/models/yolo26s.onnx && test -r /opt/models/yolo26m.onnx; fi && \
    if [ "$INSTALL_CRY" = "1" ]; then test -r /opt/models/yamnet.tflite; fi
EXPOSE 8080
ENTRYPOINT ["python", "/app/docker_service.py"]
