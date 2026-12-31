"""Build Zstd-compressed Debian 13 QEMU base images without Packer, and list what VMs install."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request

DEFAULT_DEBIAN_IMAGE_URL = (
    "https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2"
)
# The directory with the published base-<hash>.qcow2 files; tests point it at their own server.
PREBUILT_BASE_IMAGE_RELEASE_URL = os.environ.get(
    "YOLODESK_BASE_IMAGE_RELEASE_URL",
    "https://github.com/gabrys/yolodesk/releases/download/base-image",
)

# The base image is always this big; a VM can have a bigger system disk on top of it.
BASE_SYSTEM_DISK_GB = 80
BASE_APT_PACKAGES = [
    "git",
    "gh",
    "tmux",
    "ripgrep",
    "tree",
    "chromium",
    "moreutils",
    "curl",
    "ca-certificates",
    "build-essential",
    "python3",
    "cloud-guest-utils",
    "openssh-server",
]

# Steps with the same order run in parallel.
BASE_STEPS = [
    {
        "name": "docker",
        "order": 1,
        "run": """\
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
printf '%s\\n' \\
  'Types: deb' \\
  'URIs: https://download.docker.com/linux/debian' \\
  "Suites: $(. /etc/os-release && echo "$VERSION_CODENAME")" \\
  'Components: stable' \\
  "Architectures: $(dpkg --print-architecture)" \\
  'Signed-By: /etc/apt/keyrings/docker.asc' \\
  > /etc/apt/sources.list.d/docker.sources
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable docker
usermod -aG docker flynn || true
""",
    },
    {
        "name": "node-lts",
        "order": 1,
        "run": """\
NODE_VER=$(curl -fsSL https://nodejs.org/dist/index.json | python3 -c "import json,sys; print(next(x['version'] for x in json.load(sys.stdin) if x.get('lts')))")
curl -fsSL "https://nodejs.org/dist/${NODE_VER}/node-${NODE_VER}-linux-x64.tar.xz" | tar -xJ -C /opt/yolodesk/tools
ln -sfn "/opt/yolodesk/tools/node-${NODE_VER}-linux-x64" /opt/yolodesk/tools/node
for b in node npm npx; do ln -sfn "/opt/yolodesk/tools/node/bin/$b" "/opt/yolodesk/bin/$b"; done
""",
    },
    {
        "name": "uv",
        "order": 1,
        "run": "curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/opt/yolodesk/bin UV_NO_MODIFY_PATH=1 sh",
    },
    {
        "name": "aap",
        "order": 1,
        "run": "curl -fsSL https://downloads.agentapprovalprotocol.io/install.sh | env AAP_INSTALL_DIR=/opt/yolodesk/bin AAP_NO_MODIFY_PATH=1 sh",
    },
]

# Shared by the steps of the local models.
LLAMA_CPP_INSTALL = """\
set -euo pipefail
cd /opt/yolodesk/tools
if [ ! -x llama-b13735/llama-server ]; then
  curl -fsSL -o llama.tar.gz https://github.com/ggml-org/llama.cpp/releases/download/b13735/llama-b13735-bin-ubuntu-x64.tar.gz
  echo "225f8bc8050b5a897390e2d686dff5c61603c1f830351d2c2563855ad09f9dd5  llama.tar.gz" | sha256sum -c
  tar -xzf llama.tar.gz --no-same-owner
  rm llama.tar.gz
fi
"""
LLAMA_CPP_THREADS = """\
# From six CPUs on, one left free makes the model faster.
threads=$(nproc)
if [ "$threads" -gt 4 ]; then threads=$((threads - 1)); fi
"""

# Run on every start of a VM: Pi always, the others when their agent is chosen in the settings.
# "remove" runs instead for an agent that is not chosen. It uninstalls only what "run" installed,
# and keeps the logins, settings and sessions, so that the agent works again once it is chosen.
BOOT_STEPS = [
    {
        "name": "codex",
        "order": 1,
        "run": """\
npm install -g @openai/codex
ln -sfn /opt/yolodesk/tools/node/bin/codex /opt/yolodesk/bin/codex
""",
        "remove": """\
[ -e /opt/yolodesk/bin/codex ] || exit 0
npm uninstall -g @openai/codex
# A copy of the program, which the Yolodesk Agent would use.
rm -rf /home/flynn/.codex/packages/app-server-daemon
rm -f /opt/yolodesk/bin/codex
""",
    },
    {
        "name": "copilot",
        "order": 1,
        "run": """\
npm install -g @github/copilot
ln -sfn /opt/yolodesk/tools/node/bin/copilot /opt/yolodesk/bin/copilot
""",
        "remove": """\
[ -e /opt/yolodesk/bin/copilot ] || exit 0
npm uninstall -g @github/copilot
rm -f /opt/yolodesk/bin/copilot
""",
    },
    {
        "name": "claude",
        "order": 1,
        "run": """\
su - flynn -c 'curl -fsSL https://claude.ai/install.sh | bash'
if [ -x /home/flynn/.local/bin/claude ]; then install -m 0755 /home/flynn/.local/bin/claude /opt/yolodesk/bin/claude; fi
""",
        "remove": """\
[ -e /opt/yolodesk/bin/claude ] || exit 0
rm -rf /home/flynn/.local/bin/claude /home/flynn/.local/share/claude/versions
rm -f /opt/yolodesk/bin/claude
""",
    },
    {
        "name": "antigravity",
        "order": 1,
        "run": """\
su - flynn -c 'curl -fsSL https://antigravity.google/cli/install.sh | bash'
if [ -e /home/flynn/.local/bin/agy ]; then cp -a /home/flynn/.local/bin/agy /opt/yolodesk/bin/agy; fi
if [ -d /home/flynn/.gemini/antigravity-cli ]; then mkdir -p /opt/yolodesk/antigravity && cp -a /home/flynn/.gemini/antigravity-cli/. /opt/yolodesk/antigravity/; fi
""",
        "remove": """\
[ -e /opt/yolodesk/bin/agy ] || exit 0
rm -rf /home/flynn/.local/bin/agy /opt/yolodesk/antigravity
rm -f /opt/yolodesk/bin/agy
""",
    },
    # Runs the "maple" agent preset and the OpenRouter ones (or-...).
    {
        "name": "pi",
        "order": 1,
        "run": """\
npm install -g @earendil-works/pi-coding-agent@1.12.0
ln -sfn /opt/yolodesk/tools/node/bin/pi /opt/yolodesk/bin/pi
""",
    },
    # Local model for the "maple" agent preset. Runs only when chosen in the VM settings.
    # llama-server downloads the 5.5 GB model itself, in the background, and uses 6 GB of RAM.
    {
        "name": "maple",
        "order": 1,
        "run": LLAMA_CPP_INSTALL + """\
install -d -o flynn -g flynn /persist/yolodesk/maple
""" + LLAMA_CPP_THREADS + """\
cat > /etc/systemd/system/yolodesk-maple.service <<EOF
[Unit]
Description=Maple model server

[Service]
User=flynn
ExecStart=/opt/yolodesk/tools/llama-b13735/llama-server -m /persist/yolodesk/maple/maple.gguf -mu https://huggingface.co/deepgrove/maple-preview-GGUF/resolve/f5466f918e0c50cdb9d4d47a6f35813509a42a30/maple-preview-TQ2_0-head-Q4_K.gguf --alias maple -t $threads -c 32768 -np 1 --jinja -cram 0 -ctxcp 4 --sleep-idle-seconds 600 --host 127.0.0.1 --port 8036
Restart=on-failure
RestartSec=30
EOF
systemctl daemon-reload
systemctl restart yolodesk-maple
""",
    },
    # Smarter but slower local model for the "minicpm" agent preset: a 9.1 GB download, 10 GB of RAM.
    # Runs after the "maple" step: both install llama.cpp, and the wait below looks for Maple's
    # service. Without "-lm none" the model would be in memory twice, as the file and repacked.
    {
        "name": "minicpm",
        "order": 2,
        "run": LLAMA_CPP_INSTALL + """\
install -d -o flynn -g flynn /persist/yolodesk/minicpm
cat > minicpm-wait-for-ram <<'EOF'
#!/bin/sh
# Waits for 10.5 GB of free memory, and 6.5 GB more while Maple is loading or awake.
while :; do
  need=11010048
  if systemctl is-active -q yolodesk-maple &&
      ! curl -fs --max-time 2 http://127.0.0.1:8036/props | grep -q '"is_sleeping":true'; then
    need=17825792
  fi
  available=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  if [ "$available" -ge "$need" ]; then exit 0; fi
  sleep 10
done
EOF
chmod 755 minicpm-wait-for-ram
""" + LLAMA_CPP_THREADS + """\
cat > /etc/systemd/system/yolodesk-minicpm.service <<EOF
[Unit]
Description=MiniCPM5 model server

[Service]
User=flynn
ExecStartPre=/opt/yolodesk/tools/minicpm-wait-for-ram
TimeoutStartSec=infinity
ExecStart=/opt/yolodesk/tools/llama-b13735/llama-server -m /persist/yolodesk/minicpm/minicpm.gguf -mu https://huggingface.co/openbmb/MiniCPM5-15B-A2.5B-GGUF/resolve/b88a7997e986940c7c55bb6f584ff73d2322ae66/MiniCPM5-15B-A2.5B-Q4_K_M.gguf --alias minicpm -lm none -t $threads -c 32768 -np 1 --jinja --min-p 0 -cram 0 -ctxcp 4 --sleep-idle-seconds 600 --host 127.0.0.1 --port 8037
Restart=on-failure
RestartSec=30
# When memory runs out, stop this server rather than an agent.
OOMScoreAdjust=500
EOF
systemctl daemon-reload
systemctl restart --no-block yolodesk-minicpm
""",
    },
    # Turns on the "nope" agent preset, a fake model for testing Yolodesk itself, until the next
    # boot. Runs only when chosen. The model is in Yolodesk's Pi extension.
    {
        "name": "nope",
        "order": 1,
        "run": "touch /run/yolodesk-nope",
    },
    # OpenRouter runs in Pi and installs nothing. When it is not chosen, a marker turns it off in the
    # Yolodesk Agent until the next boot, and the API key stays. Hosts other than VMs have no marker.
    {
        "name": "openrouter",
        "order": 1,
        "run": "rm -f /run/yolodesk-openrouter-off",
        "remove": "touch /run/yolodesk-openrouter-off\n",
    },
]


# Bump whenever the builder changes what goes into the base image without a
# change to the constants above. The hash names the published base-<hash>.qcow2, and
# existing system.qcow2 overlays point at that exact file, so a rebuild under
# an unchanged hash would overwrite their backing file in place.
BASE_LAYOUT_VERSION = 3

# Directories mounted as tmpfs in every VM: emptied on each boot, and their
# writes never reach system.qcow2. Sizes are a share of VM RAM (tmpfs uses
# memory only for what is stored), so they follow the memory setting.
VOLATILE_TMPFS_MOUNTS: tuple[tuple[str, str, str], ...] = (
    # (mount point, size, extra mount options)
    ("/tmp", "50%", "mode=1777,strictatime,nosuid,nodev,nr_inodes=1m"),
    ("/var/tmp", "25%", "mode=1777,nosuid,nodev"),
    ("/var/cache/apt", "25%", "mode=0755,nosuid,nodev"),
    # cloud-init's early stage does not wait for local-fs.target; order the
    # mount before it so its logs land on the tmpfs and not underneath it.
    ("/var/log", "5%", "mode=0755,nosuid,nodev,noexec,"
     "x-systemd.before=cloud-init-local.service,x-systemd.before=cloud-init-main.service"),
)

# Recreated on every boot because their parent is a fresh tmpfs. systemd's own
# tmpfiles already create /var/log/journal, /var/log/private, wtmp and btmp.
VOLATILE_TMPFILES = """\
d /var/log/apt 0755 root root -
d /var/cache/apt/archives 0755 root root -
d /var/cache/apt/archives/partial 0700 _apt root -
"""


def generate_volatile_fs_script() -> str:
    """Bake the tmpfs mounts, volatile journald and tmpfiles.d into the base image.

    Takes effect on the next boot (the build VM never reboots). Idempotent.
    """
    fstab_lines = [
        f"tmpfs {mnt} tmpfs size={size},{opts} 0 0"
        for mnt, size, opts in VOLATILE_TMPFS_MOUNTS
    ]
    return "\n".join([
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "sed -i '/^# BEGIN yolodesk-volatile$/,/^# END yolodesk-volatile$/d' /etc/fstab",
        "cat >> /etc/fstab <<'EOF'",
        "# BEGIN yolodesk-volatile",
        *fstab_lines,
        "# END yolodesk-volatile",
        "EOF",
        "mkdir -p /etc/systemd/journald.conf.d /etc/tmpfiles.d",
        "cat > /etc/systemd/journald.conf.d/yolodesk-volatile.conf <<'EOF'",
        "[Journal]",
        "Storage=volatile",
        "EOF",
        "cat > /etc/tmpfiles.d/yolodesk-volatile.conf <<'EOF'",
        VOLATILE_TMPFILES.rstrip("\n"),
        "EOF",
        "systemctl daemon-reload",
        "findmnt --verify --tab-file /etc/fstab",
    ]) + "\n"


def base_config_hash() -> str:
    payload = {
        "base": {
            "debian_image_url": DEFAULT_DEBIAN_IMAGE_URL,
            "apt_packages": BASE_APT_PACKAGES,
            "steps": BASE_STEPS,
        },
        "system_disk_gb": BASE_SYSTEM_DISK_GB,
        "layout": BASE_LAYOUT_VERSION,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def _publish_base_image_link(images_dir: Path, target: Path) -> None:
    latest_link = images_dir / "base.qcow2"
    tmp_link = images_dir / ".base.qcow2.link"
    tmp_link.unlink(missing_ok=True)
    os.symlink(target.name, tmp_link)
    tmp_link.replace(latest_link)


def download_prebuilt_base_image(
    images_dir: Path,
    *,
    log: Callable[[str], None] = print,
) -> Path | None:
    """Download a matching published image, or return None to build locally."""
    images_dir.mkdir(parents=True, exist_ok=True)
    cfg_hash = base_config_hash()
    target = images_dir / f"base-{cfg_hash}.qcow2"
    if target.is_file():
        _publish_base_image_link(images_dir, target)
        return target

    url = f"{PREBUILT_BASE_IMAGE_RELEASE_URL}/{target.name}"
    tmp = images_dir / f".{target.name}.download"
    tmp.unlink(missing_ok=True)
    try:
        log(f"Looking for a published base image ({target.name})...")
        urllib.request.urlretrieve(url, tmp)
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise RuntimeError("Downloaded base image is empty")
        info = json.loads(subprocess.run(
            ["qemu-img", "info", "--output=json", str(tmp)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout)
        if info.get("format") != "qcow2" or info.get("backing-filename"):
            raise ValueError("Downloaded base image is not a standalone qcow2 image")
        tmp.chmod(0o444)
        tmp.replace(target)
        _publish_base_image_link(images_dir, target)
        log(f"Downloaded published base image: {target.name}")
        return target
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            log(f"Could not download published base image ({exc}).")
            return None
        log(f"No published base image for {target.name}.")
        return None
    except (
        OSError, RuntimeError, ValueError, subprocess.SubprocessError, urllib.error.URLError,
    ) as exc:
        log(f"Could not use published base image ({exc}).")
        return None
    finally:
        tmp.unlink(missing_ok=True)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run_steps_ordered(
    steps: list[dict[str, Any]],
    runner: Callable[[dict[str, Any]], None],
    *,
    phase: str = "boot",
    log: Callable[[str], None] | None = None,
    max_workers: int = 8,
) -> None:
    """Run steps grouped by ascending `order`; steps with the same `order` run in parallel."""
    if not steps:
        return
    waves: dict[int, list[dict[str, Any]]] = {}
    for step in steps:
        waves.setdefault(int(step["order"]), []).append(step)

    for order in sorted(waves):
        wave = waves[order]
        errors: list[str] = []
        err_lock = threading.Lock()

        def _run_one(step: dict[str, Any]) -> None:
            name = step["name"]
            t0 = time.monotonic()
            if log:
                log(f"[{phase}] starting step: {name} (order={order})")
            try:
                runner(step)
                if log:
                    log(f"[{phase}] finished step: {name} ({time.monotonic() - t0:.1f}s)")
            except Exception as exc:
                with err_lock:
                    errors.append(f"{phase} step '{name}' failed: {exc}")
                if log:
                    log(f"[{phase}] FAILED step: {name}: {exc}")

        with ThreadPoolExecutor(max_workers=min(max_workers, len(wave))) as pool:
            futures = [pool.submit(_run_one, step) for step in wave]
            for fut in futures:
                fut.result()
        if errors:
            raise RuntimeError("; ".join(errors))


def generate_base_apt_script() -> str:
    """Generate the initial OS/PATH/apt provisioning script for the base image."""
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "export DEBIAN_FRONTEND=noninteractive",
        "mkdir -p /opt/yolodesk/bin /opt/yolodesk/tools /etc/profile.d",
        "cat > /etc/profile.d/yolodesk-path.sh <<'EOF'",
        'export PATH="/opt/yolodesk/bin:/usr/local/bin:$PATH"',
        "EOF",
        "chmod 0644 /etc/profile.d/yolodesk-path.sh",
        'export PATH="/opt/yolodesk/bin:/usr/local/bin:$PATH"',
        "apt-get update",
    ]
    lines.append(f"apt-get install -y --no-install-recommends {shlex.join(BASE_APT_PACKAGES)}")
    lines.append("systemctl enable ssh || true")
    return "\n".join(lines) + "\n"


def generate_base_step_script(step: dict[str, Any]) -> str:
    """Generate the bash script for one of BASE_STEPS."""
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "export DEBIAN_FRONTEND=noninteractive",
        'export PATH="/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin:$PATH"',
    ]
    lines.append(step["run"])
    return "\n".join(lines) + "\n"


PREPARE_BASE_SCRIPT = """\
#!/usr/bin/env bash
set -euo pipefail
cloud-init clean --logs --seed
rm -rf /var/lib/cloud/instances /var/lib/cloud/instance
rm -f /etc/ssh/ssh_host_*
truncate -s 0 /etc/machine-id
rm -f /var/lib/dbus/machine-id
rm -f /home/flynn/.ssh/authorized_keys
apt-get clean
rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*
# Build-time logs would only sit hidden under the /var/log tmpfs.
find /var/log -type f -delete || true
sync
fstrim -av || true
shutdown -h now
"""


def build_base_image(
    images_dir: Path,
    *,
    log: Callable[[str], None] = print,
    stop_event: Any = None,
) -> Path:
    """Build and atomically publish a Zstd-compressed base qcow2 image."""
    images_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = images_dir / ".cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    cfg_hash = base_config_hash()
    target = images_dir / f"base-{cfg_hash}.qcow2"
    url = DEFAULT_DEBIAN_IMAGE_URL
    cached_debian = cache_dir / "debian-base.qcow2"

    if not cached_debian.exists():
        log(f"Downloading Debian cloud image from {url} ...")
        tmp_dl = cache_dir / "debian-base.qcow2.tmp"
        urllib.request.urlretrieve(url, tmp_dl)
        tmp_dl.replace(cached_debian)
        log("Debian cloud image downloaded.")

    with tempfile.TemporaryDirectory(prefix="yolodesk-build-", dir=images_dir) as tmp_str:
        tmp = Path(tmp_str)
        work_disk = tmp / "work.qcow2"
        shutil.copyfile(cached_debian, work_disk)
        subprocess.run(
            ["qemu-img", "resize", str(work_disk), f"{BASE_SYSTEM_DISK_GB}G"],
            check=True,
        )

        key_path = tmp / "build.id_ed25519"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_path)],
            check=True,
        )
        key_path.chmod(0o600)
        pubkey = Path(f"{key_path}.pub").read_text(encoding="utf-8").strip()

        user_data = {
            "hostname": "yolodesk-base",
            "disable_root": True,
            "ssh_pwauth": False,
            "users": [{
                "name": "flynn",
                "groups": ["sudo"],
                "shell": "/bin/bash",
                "lock_passwd": True,
                "sudo": "ALL=(ALL) NOPASSWD:ALL",
                "ssh_authorized_keys": [pubkey],
            }],
        }
        (tmp / "user-data").write_text("#cloud-config\n" + json.dumps(user_data), encoding="utf-8")
        (tmp / "meta-data").write_text(
            json.dumps({"instance-id": f"build-{cfg_hash}", "local-hostname": "yolodesk-base"}),
            encoding="utf-8",
        )
        seed_iso = tmp / "seed.iso"
        subprocess.run(
            ["cloud-localds", str(seed_iso), str(tmp / "user-data"), str(tmp / "meta-data")],
            check=True,
        )

        ssh_port = _pick_free_port()
        known_hosts = tmp / "known_hosts"
        ssh_cmd = [
            "ssh", "-i", str(key_path),
            "-o", "IdentitiesOnly=yes",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={known_hosts}",
            "-p", str(ssh_port),
            "flynn@127.0.0.1",
        ]

        qemu_cmd = [
            "qemu-system-x86_64",
            "-enable-kvm",
            "-machine", "q35",
            "-cpu", "host",
            "-m", "4G",
            "-smp", str(min(4, os.cpu_count() or 4)),
            "-drive", f"file={work_disk},format=qcow2,if=virtio",
            "-drive", f"file={seed_iso},format=raw,media=cdrom,readonly=on",
            "-nic", f"user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
            "-display", "none",
            "-serial", "none",
            "-no-reboot",
        ]

        log(f"Starting build VM (hash={cfg_hash}, disk={BASE_SYSTEM_DISK_GB}G)...")
        proc = subprocess.Popen(qemu_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 300
            while True:
                if stop_event is not None and stop_event.is_set():
                    raise RuntimeError("Build cancelled")
                if proc.poll() is not None:
                    err = (proc.stderr.read() if proc.stderr else "").strip()
                    raise RuntimeError(f"Build QEMU exited prematurely ({proc.returncode}): {err}")
                probe = subprocess.run(
                    ssh_cmd + ["test -f /var/lib/cloud/instance/boot-finished"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                )
                if probe.returncode == 0:
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError("Timed out waiting for build VM SSH")
                time.sleep(2)

            def _run_remote_script(script: str, *, prefix: str = "") -> None:
                run_proc = subprocess.Popen(
                    ssh_cmd + ["sudo bash -s"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                assert run_proc.stdin is not None and run_proc.stdout is not None
                run_proc.stdin.write(script)
                run_proc.stdin.close()
                for line in run_proc.stdout:
                    log(f"{prefix}{line.rstrip()}")
                if run_proc.wait() != 0:
                    raise RuntimeError(f"Provisioning failed with exit code {run_proc.returncode}")

            log("Build VM booted; installing base apt packages...")
            _run_remote_script(generate_base_apt_script())

            log(f"Running {len(BASE_STEPS)} base steps in parallel waves...")
            run_steps_ordered(
                BASE_STEPS,
                lambda step: _run_remote_script(
                    generate_base_step_script(step),
                    prefix=f"[{step['name']}] ",
                ),
                phase="base",
                log=log,
            )

            log("Configuring tmpfs for volatile directories...")
            _run_remote_script(generate_volatile_fs_script())

            _run_remote_script(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                "mkdir -p /var/lib/yolodesk\n"
                "apt-mark showmanual | sort > /var/lib/yolodesk/base-apt-manual.txt\n"
                "echo 'Base setup complete.'\n"
            )

            log("Preparing image and shutting down build VM...")
            subprocess.run(
                ssh_cmd + ["sudo bash -s"],
                input=PREPARE_BASE_SCRIPT,
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
            proc.wait(timeout=180)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

        log("Compressing base image with Zstd...")
        tmp_out = images_dir / f".base-{cfg_hash}.qcow2.tmp"
        tmp_out.unlink(missing_ok=True)
        subprocess.run(
            ["qemu-img", "convert", "-f", "qcow2", "-O", "qcow2", "-c", "-o", "compression_type=zstd",
             str(work_disk), str(tmp_out)],
            check=True,
        )
        tmp_out.chmod(0o444)
        tmp_out.replace(target)

        _publish_base_image_link(images_dir, target)
        log(f"Base image published: {target.name}")
        return target
