# syntax=docker/dockerfile:1
# Official signed ZeroTier Debian packages; works on Debian amd64 and arm64.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gnupg python3 && \
    mkdir -p /usr/share/keyrings && \
    curl -fsSL https://download.zerotier.com/contact%40zerotier.com.gpg | \
      gpg --dearmor --output /usr/share/keyrings/zerotier.gpg && \
    echo "deb [signed-by=/usr/share/keyrings/zerotier.gpg] https://download.zerotier.com/debian/bookworm bookworm main" > /etc/apt/sources.list.d/zerotier.list && \
    apt-get update && apt-get install -y --no-install-recommends zerotier-one && \
    rm -rf /var/lib/apt/lists/* /var/lib/zerotier-one && \
    mkdir -m 0700 /var/lib/zerotier-one
VOLUME ["/var/lib/zerotier-one"]
# Explicitly create searchable directories. COPY --chmod may apply file
# permissions to an implicitly created parent, and the runtime lacks DAC_OVERRIDE.
RUN mkdir -p /app /control && chmod 0755 /app /control
COPY --chmod=0644 vpn_agent.py /app/vpn_agent.py
RUN chmod 0755 /app /control && chmod 0644 /app/vpn_agent.py && \
    python3 -c 'import runpy; runpy.run_path("/app/vpn_agent.py")'
ENTRYPOINT ["python3", "/app/vpn_agent.py", "zerotier"]
