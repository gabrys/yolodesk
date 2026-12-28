"""Build Zstd-compressed Debian 13 QEMU base images from config.toml without Packer."""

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
import tomllib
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

DEFAULT_CONFIG_TOML = """\
[resources]
cpus = 4
ram_gb = 6
system_disk_gb = 80
data_disk_gb = 120

[base]
debian_image_url = "https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2"
apt_packages = [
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

[[base.steps]]
name = "docker"
order = 1
run = '''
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
'''

[[base.steps]]
name = "node-lts"
order = 1
run = '''
NODE_VER=$(curl -fsSL https://nodejs.org/dist/index.json | python3 -c "import json,sys; print(next(x['version'] for x in json.load(sys.stdin) if x.get('lts')))")
curl -fsSL "https://nodejs.org/dist/${NODE_VER}/node-${NODE_VER}-linux-x64.tar.xz" | tar -xJ -C /opt/yolodesk/tools
ln -sfn "/opt/yolodesk/tools/node-${NODE_VER}-linux-x64" /opt/yolodesk/tools/node
for b in node npm npx; do ln -sfn "/opt/yolodesk/tools/node/bin/$b" "/opt/yolodesk/bin/$b"; done
'''

[[base.steps]]
name = "uv"
order = 1
run = "curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/opt/yolodesk/bin UV_NO_MODIFY_PATH=1 sh"

[[base.steps]]
name = "aap"
order = 1
run = "curl -fsSL https://downloads.agentapprovalprotocol.io/install.sh | env AAP_INSTALL_DIR=/opt/yolodesk/bin AAP_NO_MODIFY_PATH=1 sh"

[boot]
apt_packages = []

[[boot.steps]]
name = "codex"
order = 1
run = '''
npm install -g @openai/codex
ln -sfn /opt/yolodesk/tools/node/bin/codex /opt/yolodesk/bin/codex
'''

[[boot.steps]]
name = "copilot"
order = 1
run = '''
npm install -g @github/copilot
ln -sfn /opt/yolodesk/tools/node/bin/copilot /opt/yolodesk/bin/copilot
'''

[[boot.steps]]
name = "claude-code"
order = 1
run = '''
su - flynn -c 'curl -fsSL https://claude.ai/install.sh | bash'
if [ -x /home/flynn/.local/bin/claude ]; then install -m 0755 /home/flynn/.local/bin/claude /opt/yolodesk/bin/claude; fi
'''

[[boot.steps]]
name = "antigravity"
order = 1
run = '''
su - flynn -c 'curl -fsSL https://antigravity.google/cli/install.sh | bash'
if [ -e /home/flynn/.local/bin/agy ]; then cp -a /home/flynn/.local/bin/agy /opt/yolodesk/bin/agy; fi
if [ -d /home/flynn/.gemini/antigravity-cli ]; then mkdir -p /opt/yolodesk/antigravity && cp -a /home/flynn/.gemini/antigravity-cli/. /opt/yolodesk/antigravity/; fi
'''

# Runs the "maple" agent preset and the OpenRouter ones (or-...).
[[boot.steps]]
name = "pi"
order = 1
run = '''
npm install -g @earendil-works/pi-coding-agent@1.12.0
ln -sfn /opt/yolodesk/tools/node/bin/pi /opt/yolodesk/bin/pi
'''

# Local model for the "maple" agent preset. Runs only when chosen in the first-use setup.
# llama-server downloads the 5.5 GB model itself, in the background, and uses 6 GB of RAM.
[[boot.steps]]
name = "maple"
order = 1
run = '''
set -euo pipefail
cd /opt/yolodesk/tools
if [ ! -x llama-b13735/llama-server ]; then
  curl -fsSL -o llama.tar.gz https://github.com/ggml-org/llama.cpp/releases/download/b13735/llama-b13735-bin-ubuntu-x64.tar.gz
  echo "225f8bc8050b5a897390e2d686dff5c61603c1f830351d2c2563855ad09f9dd5  llama.tar.gz" | sha256sum -c
  tar -xzf llama.tar.gz --no-same-owner
  rm llama.tar.gz
fi
install -d -o flynn -g flynn /persist/yolodesk/maple
# From six CPUs on, one left free makes the model faster.
threads=$(nproc)
if [ "$threads" -gt 4 ]; then threads=$((threads - 1)); fi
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
'''
"""


def parse_vm_config(raw: str) -> dict[str, Any]:
    """Parse and validate a declarative VM config.toml."""
    data = tomllib.loads(raw)
    res = data.get("resources")
    if not isinstance(res, dict):
        raise ValueError("Missing [resources] section")
    cpus = int(res.get("cpus", 4))
    ram_gb = int(res.get("ram_gb", 8))
    system_disk_gb = int(res.get("system_disk_gb", 80))
    data_disk_gb = int(res.get("data_disk_gb", 120))
    if not (1 <= cpus <= 64):
        raise ValueError("resources.cpus must be between 1 and 64")
    if not (1 <= ram_gb <= 256):
        raise ValueError("resources.ram_gb must be between 1 and 256")
    if not (10 <= system_disk_gb <= 1024):
        raise ValueError("resources.system_disk_gb must be between 10 and 1024")
    if not (10 <= data_disk_gb <= 4096):
        raise ValueError("resources.data_disk_gb must be between 10 and 4096")

    base = data.get("base")
    if not isinstance(base, dict):
        raise ValueError("Missing [base] section")
    debian_url = str(base.get("debian_image_url") or DEFAULT_DEBIAN_IMAGE_URL).strip()
    if not debian_url.startswith(("https://", "http://")):
        raise ValueError("base.debian_image_url must be an http(s) URL")

    def _str_list(obj: dict[str, Any], key: str) -> list[str]:
        val = obj.get(key, [])
        if not isinstance(val, list) or any(not isinstance(x, str) or not x.strip() for x in val):
            raise ValueError(f"{key} must be a list of non-empty strings")
        return [x.strip() for x in val]

    def _steps_list(obj: dict[str, Any], key: str) -> list[dict[str, Any]]:
        val = obj.get(key, [])
        if not isinstance(val, list):
            raise ValueError(f"{key} must be a list of tables")
        out: list[dict[str, Any]] = []
        for idx, step in enumerate(val):
            if not isinstance(step, dict) or not isinstance(step.get("run"), str) or not step["run"].strip():
                raise ValueError(f"{key}[{idx}] must have a non-empty 'run' string")
            entry: dict[str, Any] = {"run": step["run"]}
            if "name" in step:
                if not isinstance(step["name"], str) or not step["name"].strip():
                    raise ValueError(f"{key}[{idx}].name must be a non-empty string")
                entry["name"] = step["name"].strip()
            else:
                entry["name"] = f"step-{idx + 1}"
            if "check" in step:
                if not isinstance(step["check"], str):
                    raise ValueError(f"{key}[{idx}].check must be a string")
                entry["check"] = step["check"]
            if "order" not in step or type(step["order"]) is not int:
                raise ValueError(f"{key}[{idx}].order is required and must be an integer")
            entry["order"] = step["order"]
            out.append(entry)
        return out

    base_apt = _str_list(base, "apt_packages")
    base_steps = _steps_list(base, "steps")

    boot = data.get("boot") or {}
    if not isinstance(boot, dict):
        raise ValueError("[boot] must be a table")
    boot_apt = _str_list(boot, "apt_packages")
    boot_steps = _steps_list(boot, "steps")

    return {
        "resources": {
            "cpus": cpus,
            "ram_gb": ram_gb,
            "system_disk_gb": system_disk_gb,
            "data_disk_gb": data_disk_gb,
        },
        "base": {
            "debian_image_url": debian_url,
            "apt_packages": base_apt,
            "steps": base_steps,
        },
        "boot": {
            "apt_packages": boot_apt,
            "steps": boot_steps,
        },
    }


# Bump whenever the builder changes what goes into the base image without a
# config.toml change. The hash names the published base-<hash>.qcow2, and
# existing system.qcow2 overlays point at that exact file, so a rebuild under
# an unchanged hash would overwrite their backing file in place.
BASE_LAYOUT_VERSION = 3

# Directories mounted as tmpfs in every VM: emptied on each boot, and their
# writes never reach system.qcow2. Sizes are a share of VM RAM (tmpfs uses
# memory only for what is stored), so they follow resources.ram_gb.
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


def base_config_hash(config: dict[str, Any]) -> str:
    payload = {
        "base": config["base"],
        "system_disk_gb": config["resources"]["system_disk_gb"],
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
    config: dict[str, Any],
    *,
    log: Callable[[str], None] = print,
) -> Path | None:
    """Download a matching published image, or return None to build locally."""
    images_dir.mkdir(parents=True, exist_ok=True)
    cfg_hash = base_config_hash(config)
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


def generate_base_apt_script(config: dict[str, Any]) -> str:
    """Generate the initial OS/PATH/apt provisioning script for the base image."""
    apt_pkgs = config["base"]["apt_packages"]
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
    if apt_pkgs:
        quoted = " ".join(shlex.quote(p) for p in apt_pkgs)
        lines.append(f"apt-get install -y --no-install-recommends {quoted}")
    lines.append("systemctl enable ssh || true")
    return "\n".join(lines) + "\n"


def generate_base_step_script(step: dict[str, Any]) -> str:
    """Generate the bash script for a single [[base.steps]] entry."""
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "export DEBIAN_FRONTEND=noninteractive",
        'export PATH="/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin:$PATH"',
    ]
    check_cmd = step.get("check")
    if isinstance(check_cmd, str) and check_cmd.strip():
        lines.append(f"if ! bash -lc {shlex.quote(check_cmd)} >/dev/null 2>&1; then")
        lines.append(step["run"])
        lines.append("fi")
    else:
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
    config: dict[str, Any],
    *,
    log: Callable[[str], None] = print,
    stop_event: Any = None,
) -> Path:
    """Build and atomically publish a Zstd-compressed base qcow2 image."""
    images_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = images_dir / ".cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    cfg_hash = base_config_hash(config)
    target = images_dir / f"base-{cfg_hash}.qcow2"
    url = config["base"]["debian_image_url"]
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
        disk_gb = config["resources"]["system_disk_gb"]
        subprocess.run(
            ["qemu-img", "resize", str(work_disk), f"{disk_gb}G"],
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
            "-smp", str(min(4, config["resources"]["cpus"])),
            "-drive", f"file={work_disk},format=qcow2,if=virtio",
            "-drive", f"file={seed_iso},format=raw,media=cdrom,readonly=on",
            "-nic", f"user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
            "-display", "none",
            "-serial", "none",
            "-no-reboot",
        ]

        log(f"Starting build VM (hash={cfg_hash}, disk={disk_gb}G)...")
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
            _run_remote_script(generate_base_apt_script(config))

            base_steps = config["base"].get("steps") or []
            if base_steps:
                log(f"Running {len(base_steps)} [base.steps] in parallel waves...")
                run_steps_ordered(
                    base_steps,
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
