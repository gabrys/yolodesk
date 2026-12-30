FROM debian:13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 \
        qemu-system-x86 \
        qemu-utils \
        cloud-image-utils \
        openssh-client \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY yolodesk/yolodesk.py yolodesk/vm_builder.py yolodesk/vm_manager.py yolodesk/bundled_rules.json /app/
COPY yolodesk/yolodesk_server /app/yolodesk_server/
COPY yolodesk/ui /app/ui/
COPY yolodesk/vendor /app/vendor/
# Every module of the agent goes to managed VMs (vm_manager uploads guest/*.py).
COPY yolodesk-agent/*.py yolodesk-agent/*.js /app/guest/
COPY yolodesk-apk/dist/yolodesk.apk /app/downloads/yolodesk.apk

CMD ["python3", "-u", "/app/yolodesk.py", "serve", "--host", "0.0.0.0", "--port", "8787", "--internal-port", "8788", "--rules", "/data/rules.json"]
