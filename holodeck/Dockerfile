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

# Install the current GitHub CLI in the service image for pre-VM device login.
ARG GH_CLI_CACHE_BUST=manual
RUN echo "Refreshing gh package ($GH_CLI_CACHE_BUST)" >/dev/null \
    && install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && printf 'deb [arch=%s signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main\n' \
        "$(dpkg --print-architecture)" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY holodeck/holodeck.py holodeck/vm_builder.py holodeck/vm_manager.py /app/
COPY holodeck/vendor /app/vendor/
# Every module of the agent goes to managed VMs (vm_manager uploads guest/*.py).
COPY holodeck-agent/*.py /app/guest/
COPY holodeck-apk/dist/yolodesk.apk /app/downloads/yolodesk.apk

CMD ["python3", "-u", "/app/holodeck.py", "serve", "--host", "0.0.0.0", "--port", "8787", "--internal-port", "8788", "--rules", "/data/rules.json"]
