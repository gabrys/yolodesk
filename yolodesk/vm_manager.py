"""Manage embedded QEMU/KVM virtual machines inside the Yolodesk container."""

from __future__ import annotations

from collections import deque
import base64
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import shlex
import shutil
import socket
import struct
import subprocess
import tarfile
import tempfile
import termios
import threading
import time
from typing import Any
import uuid

from vm_builder import (
    BASE_SYSTEM_DISK_GB,
    BOOT_STEPS,
    build_base_image,
    download_prebuilt_base_image,
    run_steps_ordered,
)
from yolodesk_server.common import TMUX_PANE_PATTERN, normalize_repo_name, normalize_repo_names

VM_NAME_PATTERN = r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?"
# Agents chosen in the settings, each with a boot step of its name. Every VM gets Pi.
AGENT_CHOICES = {step["name"] for step in BOOT_STEPS} - {"pi"}
# Local models: label and the least VM memory; ui/js/vm-setup.js has the same limits.
LOCAL_MODEL_MIN_RAM_GB = {"minicpm": ("MiniCPM5", 16)}
# Saved in settings.json when they are first changed.
DEFAULT_SETTINGS: dict[str, Any] = {
    "cpus": 4,
    "ram_gb": 6,
    "system_disk_gb": BASE_SYSTEM_DISK_GB,
    "data_disk_gb": 120,
    "install_agents": ["copilot", "codex", "antigravity", "claude"],
}
SETTINGS_LIMITS = {
    "cpus": (1, 64),
    "ram_gb": (1, 256),
    "system_disk_gb": (BASE_SYSTEM_DISK_GB, 1024),
    "data_disk_gb": (10, 4096),
}
DEFAULT_VM_NAME = "default"
MAX_LOG_LINES = 400
_BASE_IMAGE_DOWNLOAD_LOCK = threading.Lock()


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _atomic_write(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        tmp.chmod(mode)
    tmp.replace(path)


def _persist_mount_script() -> str:
    return """\
#!/usr/bin/env bash
set -euo pipefail

# Format /dev/vdb on first boot if it has no filesystem yet.
if [ -b /dev/vdb ]; then
  if ! blkid /dev/vdb >/dev/null 2>&1; then
    mkfs.ext4 -F -L yolodesk-data /dev/vdb
  fi
  mkdir -p /persist
  if ! mountpoint -q /persist; then
    mount /dev/vdb /persist
  fi
  # Fills a disk made bigger in the settings.
  resize2fs /dev/vdb
  if ! grep -Fq '/persist ext4' /etc/fstab; then
    printf 'LABEL=yolodesk-data /persist ext4 defaults,nofail 0 2\\n' >> /etc/fstab
  fi
  if [ ! -d /persist/home/flynn ]; then
    mkdir -p /persist/home/flynn
    if [ -d /home/flynn ]; then
      cp -a /home/flynn/. /persist/home/flynn/ || true
    fi
    chown -R flynn:flynn /persist/home/flynn
  fi
  if ! mountpoint -q /home/flynn; then
    # Preserve runner authorized_keys from cloud-init before bind-mounting.
    TMP_AK=""
    if [ -f /home/flynn/.ssh/authorized_keys ]; then
      TMP_AK="$(mktemp)"
      cp /home/flynn/.ssh/authorized_keys "$TMP_AK"
    fi
    mount --bind /persist/home/flynn /home/flynn
    if [ -n "$TMP_AK" ]; then
      mkdir -p /home/flynn/.ssh
      chmod 0700 /home/flynn/.ssh
      cp "$TMP_AK" /home/flynn/.ssh/authorized_keys
      chmod 0600 /home/flynn/.ssh/authorized_keys
      chown -R flynn:flynn /home/flynn/.ssh
      rm -f "$TMP_AK"
    fi
  fi
  if ! grep -Fq '/persist/home/flynn /home/flynn none bind' /etc/fstab; then
    printf '/persist/home/flynn /home/flynn none bind,nofail 0 0\\n' >> /etc/fstab
  fi
fi

# Models often look for the project in /workspace. A real directory there is left alone.
if [ -L /workspace ] || [ ! -e /workspace ]; then
  ln -sfn /home/flynn /workspace
fi
"""


def _tmux_setup_script() -> str:
    return """\
#!/usr/bin/env bash
set -euo pipefail

FLYNN_RUNTIME_DIR="/run/user/$(id -u flynn)"
loginctl enable-linger flynn

cat > /etc/tmux.conf <<EOF
set-environment -g PATH "/opt/yolodesk/bin:/home/flynn/.local/bin:/usr/local/bin:/usr/bin:/bin"
set-environment -g XDG_RUNTIME_DIR "$FLYNN_RUNTIME_DIR"
set-environment -g DBUS_SESSION_BUS_ADDRESS "unix:path=$FLYNN_RUNTIME_DIR/bus"
# agy keeps its login in a file over SSH, but looks for a keyring elsewhere. The VM has none,
# so without this a login made over SSH (Accounts) is not seen in tmux.
set-environment -g AGY_CLI_FORCE_FILE_TOKEN_STORAGE 1
set -g window-style 'bg=#000000'
EOF
chmod 0644 /etc/tmux.conf

cat > /etc/systemd/system/flynn-tmux.service <<'EOF'
[Unit]
Description=Persistent tmux session for flynn
# Not after cloud-final.service, which itself starts after multi-user.target: to break that cycle
# systemd sometimes left cloud-final out, and Yolodesk waited in vain for cloud-init to finish.
After=home-flynn.mount
StartLimitIntervalSec=0

[Service]
Type=forking
User=flynn
Group=flynn
WorkingDirectory=/home/flynn
Environment=HOME=/home/flynn
Environment=PATH=/opt/yolodesk/bin:/home/flynn/.local/bin:/usr/local/bin:/usr/bin:/bin
RuntimeDirectory=flynn-tmux
RuntimeDirectoryMode=0700
PIDFile=/run/flynn-tmux/server.pid
ExecStart=/bin/sh -ec '/usr/bin/tmux -L persistent new-session -d -s main; /usr/bin/tmux -L persistent display-message -p "#{pid}" > /run/flynn-tmux/server.pid'
ExecStop=-/usr/bin/tmux -L persistent kill-server
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/profile.d/flynn-tmux.sh <<'EOF'
if [ "$(id -un)" = flynn ] && [ -n "${SSH_TTY:-}" ] && [ -z "${TMUX:-}" ]; then
    case $- in
        *i*) exec /usr/bin/tmux -L persistent attach-session -t main ;;
    esac
fi
EOF
chmod 0644 /etc/systemd/system/flynn-tmux.service /etc/profile.d/flynn-tmux.sh
systemctl daemon-reload
systemctl enable --now flynn-tmux.service
su - flynn -c 'tmux -L persistent set-environment -g PATH "/opt/yolodesk/bin:/home/flynn/.local/bin:/usr/local/bin:/usr/bin:/bin"' || true
su - flynn -c 'tmux -L persistent set-environment -g AGY_CLI_FORCE_FILE_TOKEN_STORAGE 1' || true
"""


# Copilot's preToolUse hook timeout: a week of approval plus a minute, as for Claude Code's hook.
COPILOT_HOOK_TIMEOUT_SECONDS = 604860

AUTH_PROVIDERS = ("gh", "claude", "agy", "codex")
# OpenRouter has no login to run: its API key is pasted in the UI (set_openrouter_key).
STATUS_PROVIDERS = (*AUTH_PROVIDERS, "openrouter")
# Pi runs a stored key that starts with "!" as a command and expands "$", so allow neither.
OPENROUTER_KEY_PATTERN = r"sk-or-[A-Za-z0-9_-]{10,200}"

_AUTH_CREDENTIAL_FILES = (
    ".config/gh/hosts.yml",
    ".config/gh/config.yml",
    ".gemini/antigravity-cli/antigravity-oauth-token",
    # Used instead of the file above by newer agy versions, such as 1.6.4.
    ".gemini/antigravity-cli/antigravity-oauth-token-unified",
    ".config/antigravity/credential-user-scope",
    ".claude/.credentials.json",
    ".codex/auth.json",
    ".copilot/config.json",
    ".pi/agent/auth.json",
)


# Runs in the VM with a JSON request on stdin and prints a JSON answer. "status" describes
# clones in ~/git without network access. "fetch" fetches them and returns an error, or "", for
# each. "review" fetches one clone and lists the commits to push. "push" sends the reviewed commit to the default branch, never by force. "pull" only
# fast-forwards. Only clones on their default branch are supported.
_REPO_SCRIPT = r"""
import json, os, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ["PATH"] = "/opt/yolodesk/bin:" + os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
os.environ["GIT_TERMINAL_PROMPT"] = "0"
TRACKING = "refs/remotes/origin/"
MAX_COMMITS = 50


def git(path, *args, timeout=8):
    # Agents work in these clones, so a status must not take the index lock.
    return subprocess.run(["git", "--no-optional-locks", "-C", str(path), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace", timeout=timeout)


def output(path, *args):
    proc = git(path, *args)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def network(path, *args, timeout):
    proc = git(path, *args, timeout=timeout)
    if proc.returncode:
        lines = [line for line in proc.stderr.splitlines() if line.strip() and not line.startswith("hint:")]
        sys.exit("\n".join(lines) or f"git {args[0]} exited with {proc.returncode}.")


def origin(path):
    if not (path / ".git").exists():
        return ""
    match = re.search(r"([^/:]+/[^/:]+?)(?:\.git)?/?$", output(path, "config", "--get", "remote.origin.url"))
    return match.group(1) if match else ""


def default_branch(path):
    head = output(path, "symbolic-ref", "--quiet", TRACKING + "HEAD").removeprefix(TRACKING)
    for name in filter(None, (head, "main", "master")):
        if output(path, "rev-parse", "--verify", "--quiet", TRACKING + name):
            return name
    return ""


def checkout(path):
    target = default_branch(path)
    head = output(path, "rev-parse", "--verify", "--quiet", "HEAD")
    if not target or not head:
        return None
    if output(path, "symbolic-ref", "--quiet", "HEAD") != "refs/heads/" + target:
        return {"target": target, "supported": False}
    ahead, behind = output(path, "rev-list", "--left-right", "--count", f"{head}...{TRACKING}{target}").split()
    return {
        "target": target, "supported": True, "head": head, "ahead": int(ahead), "behind": int(behind),
        "changed": len(output(path, "status", "--porcelain").splitlines()),
    }


def status(repo):
    path = Path.home() / "git" / repo
    if not path.is_dir():
        return None
    found = {"origin": origin(path), "checkout": None}
    if found["origin"].lower() == repo.lower():
        try:
            found["checkout"] = checkout(path)
        except (subprocess.TimeoutExpired, ValueError):
            pass  # still a clone, only without details
    return found


def fetch(repo):
    path = Path.home() / "git" / repo
    try:
        if path.is_dir() and origin(path).lower() == repo.lower():
            network(path, "fetch", "--quiet", "origin", timeout=30)
    except SystemExit as exc:
        return str(exc.code)
    except subprocess.TimeoutExpired:
        return "Git did not finish in time."
    return ""


def supported_checkout(path):
    found = checkout(path)
    if not found:
        sys.exit("The clone has no commits, or GitHub has no default branch for it.")
    if not found["supported"]:
        sys.exit(f"The checkout is not on {found['target']}.")
    return found


def review(path):
    network(path, "fetch", "--quiet", "origin", timeout=60)
    found = supported_checkout(path)
    log = output(path, "log", f"--max-count={MAX_COMMITS}", "--format=%h%x1f%an%x1f%cI%x1f%s",
                 f"{TRACKING}{found['target']}..{found['head']}")
    found["commits"] = [dict(zip(("sha", "author", "date", "subject"), line.split("\x1f", 3)))
                        for line in log.split("\n") if line]
    return found


def pull(path):
    target = supported_checkout(path)["target"]
    network(path, "pull", "--quiet", "--ff-only", "origin", target, timeout=90)
    return {}


def push(path, head, target):
    if supported_checkout(path)["target"] != target:
        sys.exit("The default branch has changed. Check the commits again.")
    if git(path, "merge-base", "--is-ancestor", head, "HEAD").returncode:
        sys.exit("The checkout no longer has these commits. Check them again.")
    network(path, "push", "--quiet", "origin", f"{head}:refs/heads/{target}", timeout=120)
    return {}


request = json.load(sys.stdin)
if request["action"] == "status":
    with ThreadPoolExecutor(8) as pool:
        found = list(zip(request["repos"], pool.map(status, request["repos"])))
    answer = {repo: item for repo, item in found if item}
elif request["action"] == "fetch":
    with ThreadPoolExecutor(8) as pool:
        answer = dict(zip(request["repos"], pool.map(fetch, request["repos"])))
else:
    repo = request["repo"]
    path = Path.home() / "git" / repo
    try:
        if not path.is_dir() or origin(path).lower() != repo.lower():
            sys.exit(f"~/git/{repo} is not a clone of {repo}.")
        if request["action"] == "review":
            answer = review(path)
        elif request["action"] == "pull":
            answer = pull(path)
        else:
            answer = push(path, request["head"], request["target"])
    except subprocess.TimeoutExpired:
        sys.exit("Git did not finish in time.")
print(json.dumps(answer))
"""


# Runs in the VM with the key on stdin. An empty key removes the stored one.
_OPENROUTER_KEY_SCRIPT = r"""
import json, os, sys, tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

key = sys.stdin.read().strip()
path = Path.home() / ".pi" / "agent" / "auth.json"
if key:
    if not Path("/opt/yolodesk/bin/pi").exists():
        sys.exit("Pi is not installed in the VM: restart the VM.")
    try:
        with urlopen(Request("https://openrouter.ai/api/v1/key", headers={"Authorization": "Bearer " + key}), timeout=20):
            pass
    except HTTPError as exc:
        sys.exit("OpenRouter rejected the key." if exc.code in (401, 403) else f"OpenRouter answered HTTP {exc.code}.")
    except OSError:
        sys.exit("Could not reach OpenRouter from the VM.")
try:
    stored = json.loads(path.read_text(encoding="utf-8"))
except FileNotFoundError:
    stored = {}
except ValueError:
    stored = None
if not isinstance(stored, dict):
    sys.exit(f"{path} is damaged; not changing it.")
if key:
    stored["openrouter"] = {"type": "api_key", "key": key}
else:
    stored.pop("openrouter", None)
path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
fd, tmp = tempfile.mkstemp(dir=path.parent)
with os.fdopen(fd, "w", encoding="utf-8") as stream:
    json.dump(stored, stream, indent=2)
os.replace(tmp, path)
"""


def _agent_defaults_script() -> str:
    """Declaratively enforce 100% of non-secret agent configuration on every boot."""
    py_code = r"""
import json, re, uuid
from pathlib import Path

home = Path.home()
trusted_dirs = [str(home), "/tmp"]

# 1. Antigravity: fully managed settings.json (preserve only AAP hooks if already present).
agy_dir = home / ".gemini" / "antigravity-cli"
agy_dir.mkdir(parents=True, exist_ok=True)
agy_settings_path = agy_dir / "settings.json"
prev_hooks = None
if agy_settings_path.exists():
    try:
        prev = json.loads(agy_settings_path.read_text(encoding="utf-8"))
        if isinstance(prev, dict) and "hooks" in prev:
            prev_hooks = prev["hooks"]
    except Exception:
        pass
agy_settings = {
    "toolPermission": "always-proceed",
    "colorScheme": "terminal",
    "onboardingComplete": True,
    "trustedWorkspaces": trusted_dirs,
}
if prev_hooks is not None:
    agy_settings["hooks"] = prev_hooks
agy_settings_path.write_text(json.dumps(agy_settings, indent=2) + "\n", encoding="utf-8")

jetski_path = agy_dir / "jetski_state.pbtxt"
if not jetski_path.exists() or "post_onboarding" not in jetski_path.read_text(encoding="utf-8", errors="ignore"):
    jetski_path.write_text(
        "post_onboarding: {\n"
        "  completed_steps: POST_ONBOARDING_STEP_TYPE_MANAGER_WELCOME\n"
        "  completed_steps: POST_ONBOARDING_STEP_TYPE_USAGE_MODE\n"
        "  completed_steps: POST_ONBOARDING_STEP_TYPE_AGENT_CONFIGURATION\n"
        "  completed_steps: POST_ONBOARDING_STEP_TYPE_ADD_WORKSPACE\n"
        "}\n"
        f'installation_uuid: "{uuid.uuid4()}"\n',
        encoding="utf-8",
    )

# 2. Claude Code: enforce onboarding, theme, and trusted dirs (preserve oauthAccount/userID).
claude_json_path = home / ".claude.json"
try:
    claude_json = json.loads(claude_json_path.read_text(encoding="utf-8")) if claude_json_path.exists() else {}
    if not isinstance(claude_json, dict):
        claude_json = {}
except Exception:
    claude_json = {}
claude_json["hasCompletedOnboarding"] = True
claude_json["theme"] = "dark"
projects = claude_json.get("projects")
if not isinstance(projects, dict):
    projects = {}
for d in trusted_dirs:
    entry = projects.get(d) if isinstance(projects.get(d), dict) else {}
    entry["hasTrustDialogAccepted"] = True
    projects[d] = entry
claude_json["projects"] = projects
claude_json_path.write_text(json.dumps(claude_json, indent=2) + "\n", encoding="utf-8")

# 3. GitHub Copilot CLI: settings.json is user settings, config.json state the CLI manages
# (signed-in accounts, trustedFolders). Merge both, keeping every key Yolodesk does not set.
copilot_dir = home / ".copilot"
copilot_dir.mkdir(parents=True, exist_ok=True)
def merge_json(path, update):
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else "{}"
        # Copilot writes // comment lines above the JSON; keep them.
        header = re.match(r"(?:\s*//[^\n]*\n)*", text).group()
        data = json.loads(text[len(header):])
        if not isinstance(data, dict):
            data = {}
    except Exception:
        return
    update(data)
    path.write_text(header + json.dumps(data, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
def copilot_settings(data):
    # No system keyring in the VM: keep the login token in config.json, so it can be backed up.
    data["storeTokenPlaintext"] = True
    data["banner"] = "never"
    data.setdefault("autoUpdate", False)
def copilot_config(data):
    folders = data.get("trustedFolders") if isinstance(data.get("trustedFolders"), list) else []
    data["trustedFolders"] = folders + [d for d in trusted_dirs if d not in folders]
merge_json(copilot_dir / "settings.json", copilot_settings)
merge_json(copilot_dir / "config.json", copilot_config)
"""
    etc_configs = (
        "install -d -m 0755 /etc/codex /etc/claude-code\n"
        "cat > /etc/codex/config.toml <<'EOF'\n"
        "approval_policy = 'never'\n"
        "sandbox_mode = 'danger-full-access'\n\n"
        "[tui]\n"
        "screen_reader_detection_done = true\n\n"
        "[features]\n"
        "daemon_auto_start = false\n\n"
        '[projects."/home/flynn"]\n'
        'trust_level = "trusted"\n\n'
        '[projects."/tmp"]\n'
        'trust_level = "trusted"\n'
        "EOF\n"
        "cat > /etc/claude-code/managed-settings.json <<'EOF'\n"
        '{"theme": "dark"}\n'
        "EOF\n"
        "chmod 0644 /etc/codex/config.toml /etc/claude-code/managed-settings.json\n"
    )
    return (
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        + etc_configs
        + f"su - flynn -c {shlex.quote('python3 -c ' + shlex.quote(py_code))}\n"
    )


def _agent_setup_script(vm_name: str, internal_port: int, aap_token: str) -> str:
    hostname = f"vm:{vm_name}"
    base_url = f"http://10.0.2.2:{internal_port}"
    aap_url = f"http://127.0.0.1:{internal_port}/api/aap"
    return f"""\
#!/usr/bin/env bash
set -euo pipefail

install -d -m 0755 /opt/yolodesk/agent
install -d -m 0700 -o flynn -g flynn /etc/yolodesk-agent
if [ -f /opt/yolodesk/agent/yscript.py ]; then
  install -D -m 0755 /opt/yolodesk/agent/yscript.py /opt/yolodesk/bin/yscript
fi

cat > /etc/yolodesk-agent/agent.env <<'EOF'
YOLODESK_URL={base_url}
YOLODESK_HOSTNAME={hostname}
EOF
chown flynn:flynn /etc/yolodesk-agent/agent.env
chmod 0600 /etc/yolodesk-agent/agent.env

cat > /etc/systemd/system/yolodesk-agent.service <<'EOF'
[Unit]
Description=Yolodesk Agent (managed VM)
After=network-online.target flynn-tmux.service
Wants=network-online.target

[Service]
Type=simple
User=flynn
Group=flynn
WorkingDirectory=/home/flynn
Environment=HOME=/home/flynn
Environment=PATH=/opt/yolodesk/bin:/home/flynn/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1
EnvironmentFile=/etc/yolodesk-agent/agent.env
ExecStart=/usr/bin/python3 /opt/yolodesk/agent/yolodesk_agent.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 /etc/systemd/system/yolodesk-agent.service
systemctl daemon-reload
systemctl enable --now yolodesk-agent.service
systemctl restart yolodesk-agent.service

# aap refuses plain HTTP except on localhost, so expose the host's guest API
# on the guest's loopback and point the AAP hooks there.
cat > /etc/systemd/system/yolodesk-aap-proxy.socket <<'EOF'
[Unit]
Description=Yolodesk guest API on loopback (for AAP hooks)

[Socket]
ListenStream=127.0.0.1:{internal_port}

[Install]
WantedBy=sockets.target
EOF
cat > /etc/systemd/system/yolodesk-aap-proxy.service <<'EOF'
[Unit]
Description=Forward loopback guest API to Yolodesk host
Requires=yolodesk-aap-proxy.socket
After=yolodesk-aap-proxy.socket

[Service]
ExecStart=/usr/lib/systemd/systemd-socket-proxyd 10.0.2.2:{internal_port}
EOF
chmod 0644 /etc/systemd/system/yolodesk-aap-proxy.socket /etc/systemd/system/yolodesk-aap-proxy.service
systemctl daemon-reload
systemctl enable --now yolodesk-aap-proxy.socket

# Configure AAP hooks idempotently for installed AI CLIs.
if [ -x /opt/yolodesk/bin/aap ]; then
  for rt in claude-code codex antigravity; do
    su - flynn -c "PATH=/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin aap agent install $rt --base-url {shlex.quote(aap_url)} --instance-token {shlex.quote(aap_token)}" \\
      || echo "WARNING: aap agent install $rt failed" >&2
  done
else
  echo "WARNING: /opt/yolodesk/bin/aap missing; AAP hooks not installed" >&2
fi

# aap has no Copilot CLI runtime: Yolodesk's own preToolUse hook speaks the AAP API.
# Copilot runs a tool whose hook times out, so the hook gets more time than an approval.
su - flynn -c {shlex.quote("python3 -c " + shlex.quote(_copilot_hook_install_py(aap_url, aap_token)))} \\
  || echo "WARNING: Copilot AAP hook not installed" >&2
"""


def _copilot_hook_install_py(aap_url: str, aap_token: str) -> str:
    return (
        "import json, os\n"
        "from pathlib import Path\n"
        "home = Path.home()\n"
        "conf = home / '.config' / 'yolodesk-agent'\n"
        "conf.mkdir(parents=True, exist_ok=True)\n"
        "path = conf / 'copilot-aap.json'\n"
        "fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
        f"os.write(fd, (json.dumps({{'base_url': {aap_url!r}, 'instance_token': {aap_token!r}}}) + '\\n').encode())\n"
        "os.close(fd)\n"
        "path.chmod(0o600)\n"
        "hooks = home / '.copilot' / 'hooks'\n"
        "hooks.mkdir(parents=True, exist_ok=True)\n"
        "hook = {'type': 'command', 'bash': '/usr/bin/python3 /opt/yolodesk/agent/copilot_aap_hook.py',\n"
        f"        'matcher': '.*', 'timeoutSec': {COPILOT_HOOK_TIMEOUT_SECONDS}}}\n"
        "(hooks / 'yolodesk-aap.json').write_text(json.dumps({'version': 1, 'hooks': {'preToolUse': [hook]}}, indent=2) + '\\n')\n"
    )


def _boot_step_script(step: dict[str, Any]) -> str:
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "export DEBIAN_FRONTEND=noninteractive",
        'export PATH="/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin:$PATH"',
    ]
    lines.append(f"bash -lc {shlex.quote(step['run'].strip())}")
    return "\n".join(lines) + "\n"


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;?>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[0-9=@-Z\\-_]"
)
_HRULE_RE = re.compile(r"─{20,}")
_URL_RE = re.compile(r"https://[^\s\"'<>)\]]+")
_DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4,5})\b")


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text)


def _is_login_url(url: str) -> bool:
    low = url.lower()
    return any(tok in low for tok in (
        "accounts.google.com",
        "claude.ai",
        "anthropic.com",
        "github.com/login",
        "oauth",
        "authorize",
        "login",
        "device",
    ))


# A login nobody finishes would otherwise wait forever and keep holding its OAuth
# OAuth callback port, so later logins could not start.
LOGIN_TIMEOUT_SECONDS = 15 * 60
# Logins of agents that have AI usage. Accounts shows them as signed in once it is measured,
# or after this time if the measurement does not come.
USAGE_PROVIDERS = ("claude", "agy", "codex")
LOGIN_USAGE_WAIT_SECONDS = 3 * 60

_HTTP_STATUS_RE = re.compile(r"^HTTP/[0-9.]+\s+([0-9]{3})", re.MULTILINE)
_HTML_TAG_RE = re.compile(r"<(h1|p)\b[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)


def _session_terminal_command(pane: str) -> str:
    """Attach to the window of one pane ("<tmux server pid>:%<pane id>") and to nothing else.

    The window is linked into a tmux session of its own, so that other clients of `main` keep
    their current window, and the terminal closes with the agent instead of showing another one.
    The agent recognizes the "web-" prefix.
    """
    pane_id = pane.split(":", 1)[1]
    name = f"web-{secrets.token_hex(4)}"
    return (
        f"[ \"$(tmux -L persistent display-message -p -t {pane_id} '#{{pid}}:#{{pane_id}}')\" = '{pane}' ]"
        " || exit 1; "
        # The link replaces the placeholder; if it fails, the placeholder soon ends the session.
        f"exec tmux -L persistent new-session -s {name} 'sleep 2'"
        " \\; set-option destroy-unattached on \\; set-option status off"
        f" \\; link-window -k -s {pane_id} -t '{name}:^' \\; select-pane -t {pane_id}"
        # Drop the fixed size left by a preview, so that the window follows this terminal.
        f" \\; set-option -wu -t {pane_id} window-size"
    )


def _callback_result(returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
    """Judge a `curl -i` of an OAuth callback: delivered, refused by the CLI, or unreachable."""
    statuses = _HTTP_STATUS_RE.findall(stdout)
    status = int(statuses[-1]) if statuses else None
    reachable = returncode == 0 and status is not None
    ok = reachable and status < 400
    message = ""
    if reachable and not ok:
        body = stdout.split("\r\n\r\n", 1)[-1] if "\r\n\r\n" in stdout else stdout
        parts = [re.sub(r"\s+", " ", _strip_ansi(re.sub(r"<[^>]+>", "", m.group(2)))).strip()
                 for m in _HTML_TAG_RE.finditer(body)]
        message = ": ".join(p for p in parts if p) or f"HTTP {status}"
    elif not reachable:
        message = (stderr or stdout).strip().splitlines()[-1][:200] if (stderr or stdout).strip() else "no response"
    return {
        "ok": ok,
        "reachable": reachable,
        "status": status,
        "message": message[:300],
        "output": (stdout or stderr).strip()[:500],
    }


class LoginSession:
    """Backend wide-PTY login runner that extracts clean URLs, device codes, and logs."""

    def __init__(self, vm: "ManagedVM", provider: str) -> None:
        if provider not in AUTH_PROVIDERS:
            raise ValueError("Unsupported login provider.")
        self.vm = vm
        self.provider = provider
        self._lock = threading.RLock()
        self._state = "starting"
        self._url: str | None = None
        self._code: str | None = None
        self._error: str | None = None
        self._logs: deque[str] = deque(maxlen=250)
        self._master_fd: int | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._stop = threading.Event()
        self._finish_lock = threading.Lock()
        self._finished = False
        self._gh_git_answered = False
        self._gh_git_helper_answered = False
        self._gh_enter_sent = False
        self._agy_enter_sent = False
        self._started_at = time.monotonic()
        self._started_time = time.time()
        # Whether the provider was signed in before this login; None until checked. If it was,
        # "signed in" says nothing about this login: only the CLI's exit code ends it.
        self._was_authenticated: bool | None = None
        # First line of the CLI's own failure message, shown instead of a bare exit code.
        self._cli_error: str | None = None

    def _log(self, line: str) -> None:
        clean = line.rstrip()
        if not clean:
            return
        with self._lock:
            self._logs.append(clean)

    def start(self) -> None:
        cmd = self.vm.ssh_pty_command(self.provider, wide_login=True)
        master_fd, slave_fd = pty.openpty()
        try:
            # Wide PTY (1000 cols) so long OAuth URLs never wrap across lines.
            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 1000, 0, 0))
        except OSError:
            pass
        env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
        except OSError:
            os.close(slave_fd)
            os.close(master_fd)
            raise
        os.close(slave_fd)
        with self._lock:
            self._master_fd = master_fd
            self._proc = proc
            self._state = "waiting_user"
        self._log(f"Started {self.provider} login session (PTY 1000x40).")
        threading.Thread(target=self._reader_loop, name=f"vm-login-{self.provider}", daemon=True).start()
        threading.Thread(target=self._auth_watch_loop, name=f"vm-login-watch-{self.provider}", daemon=True).start()

    def _handle_line(self, raw_line: str) -> None:
        line = _strip_ansi(raw_line).replace("\r", "").strip()
        if not line:
            return
        self._log(_HRULE_RE.sub("────────────────────────────────", line))
        self._note_cli_error(line)
        for match in _URL_RE.finditer(line):
            candidate = match.group(0).rstrip(".,;:")
            if _is_login_url(candidate):
                with self._lock:
                    if not self._url or len(candidate) > len(self._url):
                        self._url = candidate
        if self.provider == "agy":
            low = line.lower()
            if (
                ("google oauth" in low or "continue with google" in low)
                and not self._agy_enter_sent
            ):
                self._agy_enter_sent = True
                self.send_raw("\r")
        if self.provider in ("gh", "codex"):
            code_match = _DEVICE_CODE_RE.search(line)
            if code_match:
                with self._lock:
                    self._code = code_match.group(1)
        if self.provider == "gh":
            low = line.lower()
            if "authenticate git with your github credentials" in low and not self._gh_git_answered:
                self._gh_git_answered = True
                self.send_raw("\r")
            elif "set up gh as your git credential helper" in low and not self._gh_git_helper_answered:
                self._gh_git_helper_answered = True
                self.send_raw("\x1b[B\r")
            elif "press enter" in low and not self._gh_enter_sent:
                self._gh_enter_sent = True
                self.send_raw("\r")

    def _note_cli_error(self, line: str) -> None:
        """Remember the CLI's failure message, joining a JSON body printed over several lines."""
        with self._lock:
            if self._cli_error is None:
                if re.match(r"(?i)(error|failed)\b", line):
                    self._cli_error = line[:300]
            elif self._cli_error.count("{") > self._cli_error.count("}") and len(self._cli_error) < 300:
                self._cli_error = f"{self._cli_error} {line}"[:300]

    def _reader_loop(self) -> None:
        buf = ""
        try:
            while not self._stop.is_set():
                fd = self._master_fd
                if fd is None:
                    break
                rlist, _, _ = select.select([fd], [], [], 0.35)
                if rlist:
                    try:
                        chunk = os.read(fd, 8192)
                    except OSError:
                        break
                    if not chunk:
                        break
                    if b"\x1b[6n" in chunk:
                        try:
                            self.send_raw("\x1b[40;1000R")
                        except (OSError, ValueError):
                            pass
                    text = chunk.decode("utf-8", errors="replace")
                    buf += text
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        self._handle_line(line)
                elif buf:
                    # Only flush a partial line without trailing newline after 350ms of idle,
                    # so multi-packet OAuth URLs are never split mid-chunk.
                    self._handle_line(buf)
                    buf = ""
                if self._proc is not None and self._proc.poll() is not None:
                    break
            if buf:
                self._handle_line(buf)
        finally:
            rc = None
            if self._proc is not None:
                # The PTY reaches EOF a moment before ssh exits; wait for its real exit code.
                try:
                    rc = self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    rc = None
            if rc == 0 and not self._stop.is_set():
                try:
                    self._finish_login()
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    with self._lock:
                        self._state = "failed"
                        self._error = str(exc)
            with self._lock:
                if self._state in ("starting", "waiting_user"):
                    if rc == 0:
                        self._state = "success"
                        self._log("Login process completed successfully.")
                    elif self._stop.is_set():
                        self._state = "cancelled"
                    else:
                        failure = self._cli_error or f"Login process exited with code {rc}"
                        # Check once if credentials were actually saved before marking failed.
                        try:
                            if self._was_authenticated is False and \
                                    self.vm.auth_status().get(self.provider, {}).get("authenticated"):
                                self._note_signed_in()
                                self._state = "success"
                                self._log("Credentials detected — login succeeded.")
                            else:
                                self._state = "failed"
                                self._error = failure
                        except Exception:
                            self._state = "failed"
                            self._error = failure
            self._cleanup_process()

    def _finish_login(self) -> None:
        """Run the follow-up steps of a successful login once, before reporting success.

        Both the reader (CLI exited) and the watcher (credentials detected) can get here first;
        the other one waits for the steps to end.
        """
        with self._finish_lock:
            if self._finished:
                return
            self._finished = True
            self._note_signed_in()
            if self.provider == "gh":
                self.vm.setup_gh_git()
                self._log("Signing in to Copilot with the GitHub CLI token...")
                error = self.vm.sync_copilot_login()
                self._log(f"Copilot sign-in failed: {error}" if error else "Copilot is signed in.")
                self.vm.fill_git_identity()
            try:
                self.vm.backup_agent_credentials()
            except Exception:
                pass

    def _note_signed_in(self) -> None:
        if self.provider in USAGE_PROVIDERS:
            # On a first login, usage measured since its start can only be of the new account.
            now = time.time()
            self.vm.note_login(self.provider, now, self._started_time if self.first_login else now)

    @property
    def first_login(self) -> bool:
        return self._was_authenticated is False

    def _auth_watch_loop(self) -> None:
        while not self._stop.is_set():
            time.sleep(3.0)
            with self._lock:
                if self._state not in ("starting", "waiting_user"):
                    return
                timed_out = time.monotonic() - self._started_at > LOGIN_TIMEOUT_SECONDS
                if timed_out:
                    minutes = LOGIN_TIMEOUT_SECONDS // 60
                    self._state = "failed"
                    self._error = f"Login timed out after {minutes} minutes; start it again."
            if timed_out:
                self._log(self._error or "Login timed out.")
                self._stop.set()
                self._cleanup_process()
                return
            if self._was_authenticated:
                continue
            try:
                info = self.vm.auth_status().get(self.provider, {})
                if self._was_authenticated is None:
                    if not str(info.get("detail", "")).startswith("Check failed"):
                        self._was_authenticated = bool(info.get("authenticated"))
                elif info.get("authenticated"):
                    self._log(f"{self.provider} credentials detected — login complete!")
                    self._finish_login()
                    with self._lock:
                        self._state = "success"
                    self._stop.set()
                    self._cleanup_process()
                    return
            except Exception:
                pass

    def send_raw(self, data: str) -> None:
        with self._lock:
            fd = self._master_fd
            if fd is None or self._state not in ("starting", "waiting_user"):
                raise ValueError("Login session is not active.")
        os.write(fd, data.encode("utf-8"))

    def submit(self, value: str) -> dict[str, Any]:
        trimmed = str(value or "").strip()
        if trimmed.startswith(("http://localhost:", "http://127.0.0.1:")):
            self._log("Delivering OAuth localhost callback into VM...")
            res = self.vm.forward_localhost_callback(trimmed)
            if res["ok"]:
                self._log(f"Callback accepted (HTTP {res['status']}).")
                with self._lock:
                    self._error = None
                return res
            if res["reachable"]:
                error = f"Callback rejected (HTTP {res['status']}): {res['message']}"
                if "state mismatch" in res["message"].lower():
                    error += " — this URL is from a different login attempt; open the current login link and sign in again."
            else:
                error = f"Callback not delivered: {res['message']}"
            self._log(error)
            with self._lock:
                self._error = error
            return res
        self.send_raw(trimmed + "\r")
        if trimmed:
            self._log("Sent input to login session.")
        else:
            self._log("Sent Enter to login session.")
        return {"ok": True, "output": "Sent to login session."}

    def cancel(self) -> None:
        self._stop.set()
        with self._lock:
            if self._state in ("starting", "waiting_user"):
                self._state = "cancelled"
        self._cleanup_process()

    def _cleanup_process(self) -> None:
        with self._lock:
            fd = self._master_fd
            proc = self._proc
            self._master_fd = None
            self._proc = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self._state in ("starting", "waiting_user"),
                "provider": self.provider,
                "state": self._state,
                "url": self._url,
                "code": self._code,
                "error": self._error,
                "logs": list(self._logs),
            }


class ManagedVM:
    """Runtime controller for a single named QEMU VM."""

    def __init__(
        self,
        name: str,
        *,
        data_dir: Path,
        runtime_dir: Path,
        guest_agent_dir: Path,
        internal_port: int,
    ) -> None:
        if not re.fullmatch(VM_NAME_PATTERN, name):
            raise ValueError("Invalid VM name")
        self.name = name
        self.hostname = f"vm:{name}"
        self.images_dir = data_dir / "images"
        self.vm_dir = data_dir / "vms" / name
        self.runtime_dir = runtime_dir / name
        self.guest_agent_dir = guest_agent_dir
        self.internal_port = internal_port

        self.settings_path = self.vm_dir / "settings.json"
        self.system_disk = self.vm_dir / "system.qcow2"
        self.data_disk = self.vm_dir / "data.qcow2"
        self.runner_key = self.vm_dir / "runner.id_ed25519"
        self.runner_pub = self.vm_dir / "runner.id_ed25519.pub"
        self.known_hosts = self.vm_dir / "known_hosts"
        self.seed_iso = self.vm_dir / "seed.iso"
        self.state_path = self.vm_dir / "state.json"
        self.token_path = self.vm_dir / "internal.token"
        self.secrets_dir = self.vm_dir / "secrets"
        self.auth_vault_path = self.secrets_dir / "auth-vault.json"
        self.repos_path = self.vm_dir / "repos.json"
        self.git_config_path = self.secrets_dir / "git.json"
        self.qmp_sock = self.runtime_dir / "qmp.sock"

        self._lock = threading.RLock()
        self._state = "stopped"
        self._error: str | None = None
        self._logs: deque[str] = deque(maxlen=MAX_LOG_LINES)
        self._proc: subprocess.Popen[str] | None = None
        self._ssh_port: int | None = None
        self._worker: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._login: LoginSession | None = None
        # Provider -> its last login, see _usage_wait().
        self._new_logins: dict[str, dict[str, float]] = {}
        self._stats: dict[str, Any] | None = None
        self._prev_cpu: tuple[int, int] | None = None
        self._repo_sync_lock = threading.Lock()
        self._repo_fetch_lock = threading.Lock()
        self._repo_syncs = 0
        self._repo_cloning: str | None = None
        self._repo_errors: dict[str, str] = {}

        self.vm_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.token_path.exists():
            _atomic_write(self.token_path, secrets.token_urlsafe(32) + "\n", mode=0o600)
        self._choose_openrouter_with_saved_key()

    def log(self, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        with self._lock:
            self._logs.append(line)

    @property
    def internal_token(self) -> str:
        return self.token_path.read_text(encoding="utf-8").strip()

    def base_image_path(self) -> Path:
        return self.images_dir / "base.qcow2"

    def settings(self) -> dict[str, Any]:
        if not self.settings_path.exists():
            return dict(DEFAULT_SETTINGS)
        return {**DEFAULT_SETTINGS, **json.loads(self.settings_path.read_text(encoding="utf-8"))}

    def _saved_credentials(self, name: str) -> bytes:
        """A credential file from the vault; empty when it is not there."""
        try:
            vault = json.loads(self.auth_vault_path.read_text(encoding="utf-8"))
            files = vault.get("files") if isinstance(vault, dict) else None
            encoded = files.get(name) if isinstance(files, dict) else None
            return base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
        except (OSError, ValueError):
            return b""

    def has_saved_github_auth(self) -> bool:
        credentials = self._saved_credentials(".config/gh/hosts.yml")
        return b"github.com:" in credentials and b"oauth_token:" in credentials

    def _choose_openrouter_with_saved_key(self) -> None:
        """Choose OpenRouter once where its key was saved before the choice turned it on or off."""
        if self._read_state().get("openrouter_choice_saved"):
            return
        try:
            stored = json.loads(self._saved_credentials(".pi/agent/auth.json"))
        except ValueError:
            return
        if not isinstance(stored, dict) or not stored.get("openrouter"):
            return
        settings = self.settings()
        if "openrouter" not in settings["install_agents"]:
            settings["install_agents"] = [*settings["install_agents"], "openrouter"]
            _atomic_write(self.settings_path, json.dumps(settings, indent=2) + "\n")
            self.log("OpenRouter has a saved key, so it is now chosen in the VM settings.")
        self._write_state({"openrouter_choice_saved": True})

    def _save_first_use_settings(self, settings: Any) -> None:
        if self.system_disk.exists():
            raise ValueError("First-use options can only be changed before starting the VM")
        self.save_settings(settings)

    def save_settings(self, settings: Any) -> None:
        """Save the size of the VM and its agents; they apply from its next start."""
        if not isinstance(settings, dict) or settings.keys() != DEFAULT_SETTINGS.keys():
            raise ValueError(f"settings must have exactly: {', '.join(DEFAULT_SETTINGS)}")
        for key, (low, high) in SETTINGS_LIMITS.items():
            if type(settings[key]) is not int or not low <= settings[key] <= high:
                raise ValueError(f"{key} must be an integer between {low} and {high}")
        current = self.settings()
        for key, disk in (("system_disk_gb", self.system_disk), ("data_disk_gb", self.data_disk)):
            if disk.exists() and settings[key] < current[key]:
                raise ValueError(f"{key} cannot be less than {current[key]}: disks can only grow")
        agents = settings["install_agents"]
        if not isinstance(agents, list) or any(
            not isinstance(agent, str) or agent not in AGENT_CHOICES for agent in agents
        ):
            raise ValueError("install_agents must contain only supported agent names")
        if len(set(agents)) != len(agents):
            raise ValueError("install_agents must not contain duplicates")
        for agent, (label, ram_gb) in LOCAL_MODEL_MIN_RAM_GB.items():
            if agent in agents and settings["ram_gb"] < ram_gb:
                raise ValueError(f"{label} needs at least {ram_gb} GB of VM memory")
        _atomic_write(self.settings_path, json.dumps(settings, indent=2) + "\n")
        self._write_state({"openrouter_choice_saved": True})
        self.log(f"Saved VM settings: {json.dumps(settings)}")

    def _boot_steps(self, settings: dict[str, Any]) -> list[dict[str, Any]]:
        chosen = ("pi", *settings["install_agents"])
        removals = [
            {"name": f"remove {step['name']}", "order": 0, "run": step["remove"]}
            for step in BOOT_STEPS if step["name"] not in chosen and "remove" in step
        ]
        return removals + [step for step in BOOT_STEPS if step["name"] in chosen]

    def _read_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_state(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            state = self._read_state()
            state.setdefault("instance_id", str(uuid.uuid4()))
            state.update(updates)
            _atomic_write(self.state_path, json.dumps(state) + "\n")
            return state

    def get_autostart(self) -> bool:
        return bool(self._read_state().get("autostart", False))

    def set_autostart(self, enabled: bool) -> bool:
        val = bool(enabled)
        self._write_state({"autostart": val})
        self.log(f"Auto-start {'enabled' if val else 'disabled'}.")
        return val

    def set_onboarding_state(self, state: str) -> None:
        if not isinstance(state, str) or state not in {"active", "dismissed", "complete"}:
            raise ValueError("Invalid onboarding state")
        with self._lock:
            if state == "complete" and (self._state != "ready" or not self.base_image_path().is_file()):
                raise ValueError("The VM must be ready before completing setup")
            self._write_state({"onboarding_state": state})

    def _host_disk_usage(self) -> dict[str, Any] | None:
        """Usage of the host filesystem holding the qcow2 images."""
        try:
            u = shutil.disk_usage(self.vm_dir)
        except OSError:
            return None
        gib = 1024 ** 3
        return {
            "total_gb": u.total / gib,
            "used_gb": u.used / gib,
            "free_gb": u.free / gib,
            "pct": (u.used / u.total * 100) if u.total else 0,
        }

    def _host_ram_usage(self) -> dict[str, Any] | None:
        """Host RAM usage from /proc/meminfo."""
        try:
            meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
        except OSError:
            return None
        mem: dict[str, int] = {}
        for line in meminfo.splitlines():
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            parts = val.strip().split()
            if not parts:
                continue
            try:
                mem[key] = int(parts[0])
            except ValueError:
                continue
        total_kb = mem.get("MemTotal", 0)
        if total_kb <= 0:
            return None
        avail_kb = mem.get("MemAvailable", mem.get("MemFree", 0))
        used_kb = max(0, total_kb - avail_kb)
        kib_per_gib = 1024 ** 2
        return {
            "total_gb": total_kb / kib_per_gib,
            "used_gb": used_kb / kib_per_gib,
            "free_gb": avail_kb / kib_per_gib,
            "pct": (used_kb / total_kb * 100),
        }

    def status(self) -> dict[str, Any]:
        base = self.base_image_path()
        state = self._read_state()
        onboarding_state = state.get("onboarding_state")
        if not isinstance(onboarding_state, str) or onboarding_state not in {"active", "dismissed", "complete"}:
            onboarding_state = ""
        if onboarding_state == "complete" and not base.is_file():
            onboarding_state = "active"
        settings = self.settings()
        with self._lock:
            return {
                "name": self.name,
                "hostname": self.hostname,
                "state": self._state,
                "error": self._error,
                "autostart": bool(state.get("autostart", False)),
                "onboarding_state": onboarding_state,
                "setup_openrouter": "openrouter" in settings["install_agents"],
                "kvm_available": Path("/dev/kvm").exists(),
                "base_exists": base.is_file(),
                "github_auth_saved": self.has_saved_github_auth(),
                "system_disk_exists": self.system_disk.is_file(),
                "data_disk_exists": self.data_disk.is_file(),
                "settings": settings,
                "host_disk": self._host_disk_usage(),
                "host_ram": self._host_ram_usage(),
                "host_cpus": os.cpu_count(),
                "stats": self._stats if self._state == "ready" else None,
                "logs": list(self._logs),
            }

    def _ssh_base_cmd(self) -> list[str]:
        assert self._ssh_port is not None
        return [
            "ssh", "-i", str(self.runner_key),
            "-o", "IdentitiesOnly=yes",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={self.known_hosts}",
            "-p", str(self._ssh_port),
            "flynn@127.0.0.1",
        ]

    def _remote(self, command: str, *, input_data: bytes | str | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(
            self._ssh_base_cmd() + [command],
            input=input_data,
            check=True,
            capture_output=True,
            timeout=timeout,
        )

    def _ensure_runner_key_and_seed(self) -> None:
        if not self.state_path.exists():
            _atomic_write(self.state_path, json.dumps({"instance_id": str(uuid.uuid4())}) + "\n")
        state = json.loads(self.state_path.read_text(encoding="utf-8"))

        if not self.runner_key.exists():
            tmp = self.runner_key.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)
            Path(f"{tmp}.pub").unlink(missing_ok=True)
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"yolodesk-{self.name}", "-f", str(tmp)],
                check=True,
            )
            tmp.replace(self.runner_key)
            Path(f"{tmp}.pub").unlink(missing_ok=True)
        self.runner_key.chmod(0o600)
        pubkey = subprocess.check_output(
            ["ssh-keygen", "-y", "-f", str(self.runner_key)], text=True,
        ).strip()
        _atomic_write(self.runner_pub, pubkey + "\n")

        if not self.seed_iso.exists():
            user_data = {
                "hostname": f"vm-{self.name}",
                "preserve_hostname": False,
                "manage_etc_hosts": True,
                "disable_root": True,
                "ssh_pwauth": False,
                "ssh_deletekeys": True,
                "users": [{
                    "name": "flynn",
                    "groups": ["sudo", "docker"],
                    "shell": "/bin/bash",
                    "lock_passwd": True,
                    "sudo": "ALL=(ALL) NOPASSWD:ALL",
                }],
                "write_files": [{
                    "path": "/home/flynn/.ssh/authorized_keys",
                    "owner": "flynn:flynn",
                    "permissions": "0600",
                    "defer": True,
                    "content": pubkey + "\n",
                }],
                "runcmd": [["chmod", "0700", "/home/flynn/.ssh"]],
            }
            with tempfile.TemporaryDirectory(dir=self.runtime_dir) as folder_str:
                folder = Path(folder_str)
                (folder / "user-data").write_text("#cloud-config\n" + json.dumps(user_data), encoding="utf-8")
                (folder / "meta-data").write_text(
                    json.dumps({"instance-id": state["instance_id"], "local-hostname": f"vm-{self.name}"}),
                    encoding="utf-8",
                )
                tmp_seed = self.seed_iso.with_suffix(".tmp")
                tmp_seed.unlink(missing_ok=True)
                subprocess.run(
                    ["cloud-localds", str(tmp_seed), str(folder / "user-data"), str(folder / "meta-data")],
                    check=True,
                )
                tmp_seed.replace(self.seed_iso)

    def _ensure_disks(self, settings: dict[str, Any]) -> None:
        base = self.base_image_path()
        if not base.is_file():
            raise ValueError("Base image does not exist yet; build the base image first.")
        if not self.system_disk.exists():
            tmp = self.system_disk.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)
            subprocess.run(
                ["qemu-img", "create", "-f", "qcow2", "-F", "qcow2", "-b", str(base.resolve()), str(tmp)],
                check=True,
            )
            tmp.replace(self.system_disk)
            self.log("Created fresh system.qcow2 overlay.")
        if not self.data_disk.exists():
            data_gb = settings["data_disk_gb"]
            tmp = self.data_disk.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)
            subprocess.run(
                ["qemu-img", "create", "-f", "qcow2", str(tmp), f"{data_gb}G"],
                check=True,
            )
            tmp.replace(self.data_disk)
            self.log(f"Created persistent data.qcow2 ({data_gb}G).")
        # The guest grows its file systems: / through cloud-init, /persist in _persist_mount_script.
        self._grow_disk(self.system_disk, settings["system_disk_gb"])
        self._grow_disk(self.data_disk, settings["data_disk_gb"])

    def _grow_disk(self, disk: Path, size_gb: int) -> None:
        info = subprocess.run(
            ["qemu-img", "info", "--output=json", str(disk)], check=True, capture_output=True, text=True,
        )
        if json.loads(info.stdout)["virtual-size"] < size_gb * 2**30:
            subprocess.run(["qemu-img", "resize", "-f", "qcow2", str(disk), f"{size_gb}G"], check=True)
            self.log(f"Resized {disk.name} to {size_gb}G.")

    def get_git_config(self) -> dict[str, str]:
        if not self.git_config_path.exists():
            return {"name": "", "email": ""}
        try:
            data = json.loads(self.git_config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"name": "", "email": ""}
        return {
            "name": str(data.get("name") or ""),
            "email": str(data.get("email") or ""),
        }

    def save_git_config(self, name: str, email: str) -> dict[str, str]:
        clean = {"name": str(name or "").strip()[:120], "email": str(email or "").strip()[:200]}
        if "\n" in clean["name"] or "\r" in clean["name"] or "\n" in clean["email"] or "\r" in clean["email"]:
            raise ValueError("Invalid git name or email")
        _atomic_write(self.git_config_path, json.dumps(clean) + "\n", mode=0o600)
        if self._state == "ready" and self._ssh_port is not None:
            self.sync_user_identity()
        return clean

    def sync_user_identity(self) -> None:
        """Push the persistent git user.name / user.email config into the running VM."""
        git_cfg = self.get_git_config()
        if not git_cfg["name"] and not git_cfg["email"]:
            return
        payload = json.dumps({
            "git_name": git_cfg["name"],
            "git_email": git_cfg["email"],
        }).encode("utf-8")
        script = (
            "import json, subprocess, sys\n"
            "data = json.load(sys.stdin)\n"
            "if data.get('git_name'):\n"
            "    subprocess.run(['git', 'config', '--global', 'user.name', data['git_name']], check=True)\n"
            "if data.get('git_email'):\n"
            "    subprocess.run(['git', 'config', '--global', 'user.email', data['git_email']], check=True)\n"
        )
        self._remote("python3 -c " + shlex.quote(script), input_data=payload, timeout=30)

    def fill_git_identity(self) -> None:
        """Default missing git user.name / user.email to the GitHub account's name and noreply address.

        Keeps every value already set in Yolodesk, and an identity set by hand in the VM.
        """
        git_cfg = self.get_git_config()
        if self._ssh_port is None or (git_cfg["name"] and git_cfg["email"]):
            return
        try:
            proc = self._remote(
                "export PATH=/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin; "
                "git config --global user.name >/dev/null && git config --global user.email >/dev/null && exit 0; "
                "gh auth token >/dev/null 2>&1 || exit 0; "
                "gh api user",
                timeout=20,
            )
            if not proc.stdout.strip():
                return
            user = json.loads(proc.stdout)
            login = str(user["login"])
            saved = self.save_git_config(
                git_cfg["name"] or user.get("name") or login,
                git_cfg["email"] or f"{int(user['id'])}+{login}@users.noreply.github.com",
            )
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            self.log(f"WARNING: could not set the Git identity from GitHub: {exc}")
        else:
            self.log(f"Git identity set from GitHub: {saved['name']} <{saved['email']}>.")

    def backup_agent_credentials(self) -> int:
        """Pull authenticated CLI credential files from the running VM into Yolodesk's secrets vault."""
        if self._state not in ("ready", "stopping") or self._ssh_port is None:
            return 0
        read_py = (
            "import base64, json\n"
            "from pathlib import Path\n"
            f"files = {list(_AUTH_CREDENTIAL_FILES)!r}\n"
            "home = Path.home()\n"
            "out = {'files': {}, 'claude_meta': {}}\n"
            "for rel in files:\n"
            "    p = home / rel\n"
            "    if p.is_file() and p.stat().st_size > 0:\n"
            "        out['files'][rel] = base64.b64encode(p.read_bytes()).decode('ascii')\n"
            "cj = home / '.claude.json'\n"
            "if cj.is_file():\n"
            "    try:\n"
            "        data = json.loads(cj.read_text(encoding='utf-8'))\n"
            "        for k in ('oauthAccount', 'userID'):\n"
            "            if k in data:\n"
            "                out['claude_meta'][k] = data[k]\n"
            "    except Exception:\n"
            "        pass\n"
            "print(json.dumps(out))\n"
        )
        proc = self._remote("python3 -c " + shlex.quote(read_py), timeout=20)
        pulled = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        with self._lock:
            existing = {}
            if self.auth_vault_path.exists():
                try:
                    existing = json.loads(self.auth_vault_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    existing = {}
            merged_files = dict(existing.get("files") or {})
            merged_files.update(pulled.get("files") or {})
            merged_claude = dict(existing.get("claude_meta") or {})
            merged_claude.update(pulled.get("claude_meta") or {})
            vault = {"files": merged_files, "claude_meta": merged_claude}
            _atomic_write(self.auth_vault_path, json.dumps(vault) + "\n", mode=0o600)
        count = len(merged_files)
        self.log(f"Backed up {count} agent credential file(s) to Yolodesk vault.")
        return count

    def restore_agent_credentials(self) -> int:
        """Restore saved CLI credential files from Yolodesk's secrets vault into the VM."""
        if not self.auth_vault_path.exists():
            return 0
        try:
            vault = json.loads(self.auth_vault_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        files = vault.get("files") or {}
        claude_meta = vault.get("claude_meta") or {}
        if not files and not claude_meta:
            return 0
        write_py = (
            "import base64, json, os, sys, tempfile\n"
            "from pathlib import Path\n"
            "vault = json.load(sys.stdin)\n"
            "home = Path.home()\n"
            "for rel, b64 in (vault.get('files') or {}).items():\n"
            "    if '..' in Path(rel).parts or Path(rel).is_absolute():\n"
            "        continue\n"
            "    dst = home / rel\n"
            "    dst.parent.mkdir(parents=True, exist_ok=True)\n"
            "    fd, tmp = tempfile.mkstemp(dir=dst.parent)\n"
            "    with os.fdopen(fd, 'wb') as f:\n"
            "        f.write(base64.b64decode(b64))\n"
            "    os.chmod(tmp, 0o600)\n"
            "    os.replace(tmp, dst)\n"
            "meta = vault.get('claude_meta') or {}\n"
            "if meta:\n"
            "    cj = home / '.claude.json'\n"
            "    try:\n"
            "        data = json.loads(cj.read_text(encoding='utf-8')) if cj.exists() else {}\n"
            "        if not isinstance(data, dict): data = {}\n"
            "    except Exception:\n"
            "        data = {}\n"
            "    data.update(meta)\n"
            "    cj.write_text(json.dumps(data, indent=2) + '\\n', encoding='utf-8')\n"
            "    os.chmod(cj, 0o600)\n"
        )
        self._remote(
            "python3 -c " + shlex.quote(write_py),
            input_data=json.dumps({"files": files, "claude_meta": claude_meta}).encode("utf-8"),
            timeout=20,
        )
        self.log(f"Restored {len(files)} agent credential file(s) from Yolodesk vault.")
        return len(files)

    def setup_gh_git(self) -> None:
        """Configure gh as the Git HTTPS credential helper (clone/pull/push without SSH keys)."""
        if self._ssh_port is None:
            return
        try:
            self._remote(
                "env PATH=/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin gh auth setup-git",
                timeout=15,
            )
        except Exception:
            pass

    def sync_copilot_login(self) -> str | None:
        """Sign Copilot in with the GitHub CLI's token; returns an error message, or None.

        Does nothing when gh is signed out, Copilot is not installed, or Copilot already has
        gh's current token. The token only goes through pipes, never into argv or the log.
        """
        if self._ssh_port is None:
            return None
        try:
            self._remote(
                "export PATH=/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin; set -o pipefail; "
                "command -v copilot >/dev/null || exit 0; "
                "gh auth token >/dev/null 2>&1 || exit 0; "
                "gh auth token | grep -qF -f - \"$HOME/.copilot/config.json\" 2>/dev/null && exit 0; "
                "gh auth token | copilot login --with-token",
                timeout=60,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or b"").decode("utf-8", errors="replace").strip()
            error = detail.splitlines()[-1][:300] if detail else f"copilot exited with {exc.returncode}"
        except subprocess.TimeoutExpired:
            error = "copilot login timed out"
        except OSError as exc:
            error = str(exc)
        else:
            return None
        self.log(f"WARNING: Copilot sign-in with the gh token failed: {error}")
        return error

    def set_openrouter_key(self, key: Any) -> None:
        """Store the OpenRouter API key in the VM's Pi, or remove it when empty.

        The VM checks the key with OpenRouter first. The key only goes through stdin,
        never into argv or the log.
        """
        key = key.strip() if isinstance(key, str) else None
        if key is None or key and not re.fullmatch(OPENROUTER_KEY_PATTERN, key):
            raise ValueError("This is not an OpenRouter API key (sk-or-...).")
        if self._state != "ready" or self._ssh_port is None:
            raise ValueError("VM must be running.")
        try:
            self._remote("python3 -c " + shlex.quote(_OPENROUTER_KEY_SCRIPT), input_data=key.encode(), timeout=40)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
            raise ValueError(detail.splitlines()[-1][:300] if detail else "Could not save the key.") from None
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("Could not save the key: the VM did not answer.") from None
        self.log("OpenRouter key saved." if key else "OpenRouter key removed.")
        try:
            self.backup_agent_credentials()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.log(f"WARNING: could not back up agent credentials: {exc}")

    def get_repos(self) -> list[str]:
        if not self.repos_path.exists():
            return []
        try:
            data = json.loads(self.repos_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(data, list):
            return []
        out: list[str] = []
        for item in data:
            try:
                clean = normalize_repo_name(item)
                if clean not in out:
                    out.append(clean)
            except ValueError:
                continue
        return out

    def save_repos(self, repos: Any) -> list[str]:
        cleaned = normalize_repo_names(repos)
        with self._lock:
            _atomic_write(self.repos_path, json.dumps(cleaned, indent=2) + "\n")
        self.log(f"Saved {len(cleaned)} configured repo(s).")
        return cleaned

    def add_repos(self, repos: Any) -> list[str]:
        """Add repos to the saved list, keeping the ones already there."""
        if not isinstance(repos, list):
            raise ValueError("repos must be a list")
        with self._lock:
            return self.save_repos([*self.get_repos(), *repos])

    def repos_status(self) -> dict[str, Any]:
        configured = self.get_repos()
        vm_ready = self._state == "ready" and self._ssh_port is not None
        with self._lock:
            syncing = self._repo_syncs > 0
            cloning = self._repo_cloning
            errors = dict(self._repo_errors)
        # Existing ~/git/<owner>/<repo> directories, with the "owner/repo" of their origin remote.
        present: dict[str, Any] = {}
        if vm_ready and configured:
            try:
                present = self._run_repo_script({"action": "status", "repos": configured}, timeout=30)
            except Exception:
                present = {}
        items = []
        for repo in configured:
            state, error, checkout = "pending", "", None
            if repo == cloning:
                state = "cloning"
            elif repo in present:
                origin = present[repo]["origin"]
                if origin.lower() == repo.lower():
                    state, checkout = "cloned", present[repo]["checkout"]
                else:
                    state = "failed"
                    error = (f"~/git/{repo} is a clone of {origin}" if origin
                             else f"~/git/{repo} already exists and is not a clone of {repo}")
            elif repo in errors:
                state, error = "failed", errors[repo]
            elif vm_ready and syncing:
                state = "cloning"
            items.append({"repo": repo, "cloned": state == "cloned", "state": state, "error": error,
                          "checkout": checkout})
        return {"vm_ready": vm_ready, "repos": items}

    def _run_repo_script(self, request: dict[str, Any], timeout: int) -> dict[str, Any]:
        proc = self._remote(
            "python3 -c " + shlex.quote(_REPO_SCRIPT), input_data=json.dumps(request).encode(), timeout=timeout,
        )
        return json.loads(proc.stdout.decode("utf-8", errors="replace"))

    def _run_repo_action(self, request: dict[str, Any], timeout: int) -> dict[str, Any]:
        """Review, pull or push one listed clone; a failure raises ValueError with git's message."""
        if self._state != "ready" or self._ssh_port is None:
            raise ValueError("VM must be running.")
        if request["repo"] not in self.get_repos():
            raise ValueError("Unknown repository.")
        try:
            return self._run_repo_script(request, timeout)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
            raise ValueError(detail[-2000:] or "The VM could not run git.") from None
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("The VM did not answer.") from None

    def fetch_repos(self) -> dict[str, str]:
        """Fetch all listed clones from GitHub; returns the errors of those that failed."""
        if self._state != "ready" or self._ssh_port is None:
            raise ValueError("VM must be running.")
        # One at a time: two fetches of one clone can fail on each other's ref locks.
        with self._repo_fetch_lock:
            repos = [repo for repo in self.get_repos() if repo != self._repo_cloning]
            if not repos:
                return {}
            try:
                errors = self._run_repo_script({"action": "fetch", "repos": repos}, timeout=180)
            except (OSError, ValueError, subprocess.SubprocessError):
                raise ValueError("The VM did not answer.") from None
        return {repo: error for repo, error in errors.items() if error}

    def review_repo(self, repo: Any) -> dict[str, Any]:
        """Fetch a clone and return its checkout status, with the commits its default branch lacks."""
        with self._repo_fetch_lock:  # not during the background fetch of all clones
            return self._run_repo_action({"action": "review", "repo": repo}, timeout=100)

    def pull_repo(self, repo: Any) -> None:
        """Fast-forward a clone to its default branch on GitHub."""
        self._run_repo_action({"action": "pull", "repo": repo}, timeout=130)
        self.log(f"[repos] pulled {repo}")

    def push_repo(self, repo: Any, head: Any, target: Any) -> None:
        """Push the reviewed commit `head` to the default branch `target`, without force."""
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            raise ValueError("Invalid commit.")
        if not isinstance(target, str) or not target:
            raise ValueError("Invalid branch.")
        self._run_repo_action({"action": "push", "repo": repo, "head": head, "target": target}, timeout=160)
        self.log(f"[repos] pushed {repo} {head[:12]} to {target}")

    def list_github_repos(self) -> list[dict[str, Any]]:
        if self._state != "ready" or self._ssh_port is None:
            raise ValueError("VM must be ready to list GitHub repositories.")
        proc = self._remote(
            "env PATH=/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin "
            "gh repo list --limit 100 --json nameWithOwner,isPrivate,description",
            timeout=25,
        )
        data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        if not isinstance(data, list):
            return []
        return [
            {
                "repo": str(item.get("nameWithOwner") or ""),
                "private": bool(item.get("isPrivate")),
                "description": str(item.get("description") or "")[:120],
            }
            for item in data if isinstance(item, dict) and item.get("nameWithOwner")
        ]

    def create_repo(self, name: Any) -> str:
        """Create a private GitHub repo "owner/repo" with only a README (so it can be cloned) and add it to the list.

        Returns the new "owner/repo". Cloning into ~/git is left to sync_repos.
        """
        if self._state != "ready" or self._ssh_port is None:
            raise ValueError("VM must be ready to create a GitHub repository.")
        clean = normalize_repo_name(name)
        gh = "env PATH=/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin gh"
        try:
            self._remote(f"{gh} repo create {shlex.quote(clean)} --private --add-readme", timeout=60)
            proc = self._remote(
                f"{gh} repo view {shlex.quote(clean)} --json nameWithOwner -q .nameWithOwner", timeout=30,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
            raise ValueError(detail.splitlines()[-1] if detail else f"gh exited with {exc.returncode}") from exc
        repo = normalize_repo_name(proc.stdout.decode("utf-8", errors="replace").strip())
        self.log(f"[repos] created private GitHub repo {repo}")
        self.add_repos([repo])
        return repo

    def start_repo_sync(self) -> None:
        """Run sync_repos in the background; repos_status reports missing repos as cloning from now on."""
        with self._lock:
            self._repo_syncs += 1
            self._repo_errors.clear()

        def _run() -> None:
            try:
                self.sync_repos()
            finally:
                with self._lock:
                    self._repo_syncs -= 1

        threading.Thread(target=_run, name=f"vm-repos-{self.name}", daemon=True).start()

    def sync_repos(self) -> None:
        """Clone any configured repos missing from ~/git/<owner>/<repo> via `gh repo clone` (skips existing dirs)."""
        # One at a time: a second sync must not see a half-made clone.
        with self._repo_sync_lock:
            self._sync_repos()

    def _sync_repos(self) -> None:
        if self._ssh_port is None:
            return
        repos = self.get_repos()
        if not repos:
            return
        self.setup_gh_git()
        for repo in repos:
            with self._lock:
                self._repo_cloning = repo
                self._repo_errors.pop(repo, None)
            owner = repo.split("/", 1)[0]
            cmd = (
                f"set -euo pipefail; mkdir -p \"$HOME/git/\"{shlex.quote(owner)}; "
                f"if [ -d \"$HOME/git/\"{shlex.quote(repo)} ]; then echo SKIP; else "
                f"env PATH=/opt/yolodesk/bin:/usr/local/bin:/usr/bin:/bin "
                f"gh repo clone {shlex.quote(repo)} \"$HOME/git/\"{shlex.quote(repo)}; echo CLONED; fi"
            )
            try:
                proc = self._remote(cmd, timeout=180)
                out = proc.stdout.decode("utf-8", errors="replace").strip().splitlines()
                if out and out[-1] == "CLONED":
                    self.log(f"[repos] cloned {repo} -> ~/git/{repo}")
            except Exception as exc:
                if isinstance(exc, subprocess.TimeoutExpired):
                    error = "Cloning timed out"
                else:
                    stderr = getattr(exc, "stderr", None) or b""
                    detail = stderr.decode("utf-8", errors="replace").strip()
                    error = detail.splitlines()[-1][:300] if detail else str(exc)
                with self._lock:
                    self._repo_errors[repo] = error
                self.log(f"[repos] failed to clone {repo}: {error}")
            finally:
                with self._lock:
                    self._repo_cloning = None

    def auth_status(self) -> dict[str, Any]:
        git_cfg = self.get_git_config()
        result: dict[str, Any] = {
            "git": git_cfg,
            "vm_ready": self._state == "ready" and self._ssh_port is not None,
            "gh": {"authenticated": False, "detail": "VM not running"},
            "claude": {"authenticated": False, "detail": "VM not running"},
            "agy": {"authenticated": False, "detail": "VM not running"},
            "codex": {"authenticated": False, "detail": "VM not running"},
            "openrouter": {"authenticated": False, "detail": "VM not running"},
        }
        if not result["vm_ready"]:
            return result
        probe_py = (
            "import json, os, shutil, subprocess\n"
            "from pathlib import Path\n"
            "env = {**os.environ, 'PATH': '/opt/yolodesk/bin:/home/flynn/.local/bin:/usr/local/bin:/usr/bin:/bin'}\n"
            # An agent left out in the first-use setup is not installed; the others still count.
            "def run(cmd):\n"
            "    try:\n"
            "        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=8)\n"
            "    except FileNotFoundError:\n"
            "        return subprocess.CompletedProcess(cmd, 127, '', '')\n"
            "out = {}\n"
            "p = run(['gh', 'auth', 'status'])\n"
            "gh_txt = (p.stdout + '\\n' + p.stderr).strip()\n"
            "import re\n"
            # gh 2.46 exits with 0 even when GitHub rejects the token, so its text decides.
            "m = re.search(r'Logged in to github\\.com (?:account|as) ([A-Za-z0-9-]+)', gh_txt)\n"
            "gh_ok = p.returncode == 0 and m is not None\n"
            "out['gh'] = {'authenticated': gh_ok, 'detail': m.group(1) if gh_ok else 'Not logged in'}\n"
            "if gh_ok: out['gh']['login'] = m.group(1)\n"
            "p_cl = run(['claude', 'auth', 'status'])\n"
            "claude_ok = False\n"
            "claude_detail = 'Not logged in'\n"
            "try:\n"
            "    raw_cl = p_cl.stdout or ''\n"
            "    cl_json = json.loads(raw_cl[raw_cl.find('{'):raw_cl.rfind('}') + 1])\n"
            "    claude_ok = bool(cl_json.get('loggedIn'))\n"
            "    if claude_ok:\n"
            "        claude_detail = cl_json.get('email') or cl_json.get('authMethod') or 'Logged in'\n"
            "except Exception:\n"
            "    claude_creds = Path.home() / '.claude' / '.credentials.json'\n"
            "    claude_ok = claude_creds.is_file() and claude_creds.stat().st_size > 10\n"
            "    if claude_ok: claude_detail = 'Credentials found'\n"
            "out['claude'] = {'authenticated': claude_ok, 'detail': claude_detail}\n"
            "p_agy = run(['agy', 'login', '--status'])\n"
            "agy_ok = p_agy.returncode == 0\n"
            # agy 1.6.4 prints "Signed in as <email> (Google OAuth).".
            "agy_m = re.search(r'Signed in as ([^\\s@]+@[^\\s@]+)', (p_agy.stdout or '') + (p_agy.stderr or ''))\n"
            "agy_email = agy_m.group(1) if agy_m else None\n"
            "out['agy'] = {'authenticated': agy_ok, 'detail': str(agy_email or 'Logged in') if agy_ok else 'Not logged in'}\n"
            "p_cx = run(['codex', 'login', 'status'])\n"
            "cx_txt = (p_cx.stdout + '\\n' + p_cx.stderr).strip()\n"
            "out['codex'] = {'authenticated': p_cx.returncode == 0, 'detail': cx_txt.splitlines()[0] if cx_txt else ('Logged in' if p_cx.returncode == 0 else 'Not logged in')}\n"
            # Accounts leaves out the agents that are not installed.
            "for name in ('claude', 'agy', 'codex'):\n"
            "    out[name]['installed'] = shutil.which(name, path=env['PATH']) is not None\n"
            "try:\n"
            "    or_key = json.loads((Path.home() / '.pi/agent/auth.json').read_text())['openrouter']['key']\n"
            "except Exception:\n"
            "    or_key = None\n"
            "or_ok = isinstance(or_key, str) and bool(or_key)\n"
            "out['openrouter'] = {'authenticated': or_ok, 'detail': 'Key …' + or_key[-4:] if or_ok else 'Not logged in'}\n"
            "print(json.dumps(out))\n"
        )
        try:
            proc = self._remote("python3 -c " + shlex.quote(probe_py), timeout=15)
            parsed = json.loads(proc.stdout.decode("utf-8", errors="replace"))
            for key in STATUS_PROVIDERS:
                if isinstance(parsed.get(key), dict):
                    result[key] = parsed[key]
            for key in USAGE_PROVIDERS:
                wait = self._usage_wait(key) if result[key].get("authenticated") else None
                if wait is not None:
                    result[key]["usage_wait"] = wait
        except Exception as exc:
            for key in STATUS_PROVIDERS:
                result[key] = {"authenticated": False, "detail": f"Check failed: {exc}"}
        return result

    def note_login(self, provider: str, signed_in_at: float, usage_since: float) -> None:
        # Not under self._lock: called with the login session locked, and start_login() takes
        # the two locks in the opposite order. The same goes for _usage_wait().
        self._new_logins[provider] = {"signed_in_at": signed_in_at, "usage_since": usage_since}

    def _usage_wait(self, provider: str) -> dict[str, float] | None:
        """What AI usage a new login of the provider waits for; None when it does not wait.

        `signed_in_at`: any measurement started since then will do, even a failed one.
        `usage_since`: a successful one started since then will do.
        An empty dict: the login is still being finished.
        """
        session, login = self._login, self._new_logins.get(provider)
        if session is not None and session.provider == provider and session.first_login \
                and session.status()["active"]:
            return {}
        if login is None or not 0 <= time.time() - login["signed_in_at"] < LOGIN_USAGE_WAIT_SECONDS:
            return None
        return dict(login)

    def forward_localhost_callback(self, callback_url: str) -> dict[str, Any]:
        """Deliver an OAuth localhost callback URL from the user's browser into the VM."""
        if self._state != "ready" or self._ssh_port is None:
            raise ValueError("VM must be ready.")
        url = str(callback_url or "").strip()
        if not re.fullmatch(r"http://(?:localhost|127\.0\.0\.1):[0-9]{2,5}/[^\s\"'<>]{0,4000}", url):
            raise ValueError("Callback URL must start with http://localhost:<port>/ or http://127.0.0.1:<port>/")
        proc = subprocess.run(
            self._ssh_base_cmd() + ["curl -sS -i --max-time 10 " + shlex.quote(url)],
            capture_output=True, text=True, timeout=15,
        )
        return _callback_result(proc.returncode, proc.stdout or "", proc.stderr or "")

    def ssh_pty_command(
        self, mode: str = "shell", *, wide_login: bool = False, pane: str | None = None,
    ) -> list[str]:
        """Build an interactive `ssh -tt` command into the running VM.

        Mode "session" needs the address of the tmux pane of an agent session.
        """
        if self._state != "ready" or self._ssh_port is None:
            raise ValueError("VM is not ready.")
        extra_env = "BROWSER=echo NO_BROWSER=1 " if wide_login else ""
        env_prefix = (
            f"export TERM=xterm-256color COLORTERM=truecolor {extra_env}"
            "PATH=/opt/yolodesk/bin:/home/flynn/.local/bin:/usr/local/bin:/usr/bin:/bin; "
        )
        if mode == "shell":
            remote_cmd = env_prefix + "exec tmux -L persistent attach -t main || exec bash -l"
        elif mode == "session":
            if not isinstance(pane, str) or not re.fullmatch(TMUX_PANE_PATTERN, pane):
                raise ValueError("Invalid tmux pane.")
            remote_cmd = env_prefix + _session_terminal_command(pane)
        elif mode == "claude":
            remote_cmd = env_prefix + "exec claude auth login || exec claude"
        elif mode == "agy":
            # agy may refuse to log in over an existing account, so sign out of it first.
            remote_cmd = env_prefix + (
                "if agy login --status >/dev/null 2>&1; then agy logout || exit 1; fi; "
                "exec agy login --no-browser"
            )
        elif mode == "codex":
            remote_cmd = env_prefix + "exec codex login --device-auth"
        elif mode == "gh":
            remote_cmd = env_prefix + "exec gh auth login -h github.com -p https -w --insecure-storage"
        else:
            raise ValueError("Unsupported terminal mode.")
        return [
            "ssh", "-tt", "-i", str(self.runner_key),
            "-o", "IdentitiesOnly=yes",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={self.known_hosts}",
            "-p", str(self._ssh_port),
            "flynn@127.0.0.1",
            remote_cmd,
        ]

    def start_login(self, provider: str) -> dict[str, Any]:
        with self._lock:
            if self._login is not None:
                self._login.cancel()
            session = LoginSession(self, provider)
            self._login = session
        try:
            session.start()
        except (OSError, ValueError):
            with self._lock:
                if self._login is session:
                    self._login = None
            raise
        return session.status()

    def login_status(self) -> dict[str, Any]:
        with self._lock:
            session = self._login
        if session is None:
            return {"active": False, "provider": None, "state": "idle", "url": None, "code": None, "error": None, "logs": []}
        return session.status()

    def submit_login(self, value: str) -> dict[str, Any]:
        with self._lock:
            session = self._login
        if session is None:
            raise ValueError("No login session is active.")
        result = session.submit(value)
        return {**session.status(), "submit_result": result}

    def cancel_login(self) -> dict[str, Any]:
        with self._lock:
            session = self._login
        if session is not None:
            session.cancel()
            return session.status()
        return self.login_status()

    def _collect_stats(self) -> None:
        """Sample lightweight CPU/RAM/procs/disk/uptime stats from the running guest."""
        probe = (
            "import json, os\n"
            "from pathlib import Path\n"
            "uptime = float(Path('/proc/uptime').read_text().split()[0])\n"
            "cpu_parts = [int(x) for x in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]\n"
            "cpu_total = sum(cpu_parts)\n"
            "cpu_idle = cpu_parts[3] + (cpu_parts[4] if len(cpu_parts) > 4 else 0)\n"
            "mem = {}\n"
            "for line in Path('/proc/meminfo').read_text().splitlines():\n"
            "    k, v = line.split(':', 1)\n"
            "    mem[k] = int(v.strip().split()[0])\n"
            "mem_total = mem.get('MemTotal', 0)\n"
            "mem_avail = mem.get('MemAvailable', mem.get('MemFree', 0))\n"
            "mem_used = max(0, mem_total - mem_avail)\n"
            "procs = sum(1 for name in os.listdir('/proc') if name.isdigit())\n"
            "load_1m = float(Path('/proc/loadavg').read_text().split()[0])\n"
            "def disk(path):\n"
            "    try:\n"
            "        st = os.statvfs(path)\n"
            "        tot = st.f_blocks * st.f_frsize\n"
            "        used = (st.f_blocks - st.f_bfree) * st.f_frsize\n"
            "        if tot <= 0:\n"
            "            return None, None, None\n"
            "        return round(100.0 * used / tot, 1), round(used / 2**30, 1), round(tot / 2**30, 1)\n"
            "    except OSError:\n"
            "        return None, None, None\n"
            "sys_pct, sys_used, sys_total = disk('/')\n"
            "data_pct, data_used, data_total = disk('/persist')\n"
            "print(json.dumps({\n"
            "    'uptime_sec': int(uptime),\n"
            "    'cpu_total': cpu_total, 'cpu_idle': cpu_idle, 'ncpu': os.cpu_count() or 1,\n"
            "    'ram_used_mb': round(mem_used / 1024), 'ram_total_mb': round(mem_total / 1024),\n"
            "    'ram_pct': round(100.0 * mem_used / mem_total, 1) if mem_total > 0 else 0.0,\n"
            "    'procs': procs, 'load_1m': load_1m,\n"
            "    'disk_sys_pct': sys_pct, 'disk_sys_used_gb': sys_used, 'disk_sys_total_gb': sys_total,\n"
            "    'disk_data_pct': data_pct, 'disk_data_used_gb': data_used, 'disk_data_total_gb': data_total,\n"
            "}))\n"
        )
        try:
            proc = self._remote("python3 -c " + shlex.quote(probe), timeout=8)
            raw = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        except Exception:
            return
        total = int(raw.get("cpu_total", 0))
        idle = int(raw.get("cpu_idle", 0))
        cpu_pct = 0.0
        with self._lock:
            if self._prev_cpu is not None:
                dt = total - self._prev_cpu[0]
                di = idle - self._prev_cpu[1]
                if dt > 0:
                    cpu_pct = round(max(0.0, min(100.0, 100.0 * (dt - di) / dt)), 1)
            self._prev_cpu = (total, idle)
            self._stats = {
                "uptime_sec": raw["uptime_sec"],
                "cpu_pct": cpu_pct,
                "ram_pct": raw["ram_pct"],
                "ram_used_mb": raw["ram_used_mb"],
                "ram_total_mb": raw["ram_total_mb"],
                "procs": raw["procs"],
                "load_1m": raw["load_1m"],
                "disk_sys_pct": raw["disk_sys_pct"],
                "disk_data_pct": raw["disk_data_pct"],
                "ncpu": raw.get("ncpu"),
                "disk_sys_used_gb": raw.get("disk_sys_used_gb"),
                "disk_sys_total_gb": raw.get("disk_sys_total_gb"),
                "disk_data_used_gb": raw.get("disk_data_used_gb"),
                "disk_data_total_gb": raw.get("disk_data_total_gb"),
            }

    def _upload_guest_agent(self) -> None:
        if not self.guest_agent_dir.is_dir():
            self.log(f"Warning: guest agent directory {self.guest_agent_dir} not found; skipping agent upload.")
            return
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for item in sorted([*self.guest_agent_dir.glob("*.py"), *self.guest_agent_dir.glob("*.js")]):
                tar.add(item, arcname=item.name)
        self._remote(
            "sudo mkdir -p /opt/yolodesk/agent && sudo tar -xzf - -C /opt/yolodesk/agent",
            input_data=buf.getvalue(),
            timeout=60,
        )

    def _qmp_powerdown(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            with socket.socket(socket.AF_UNIX) as conn:
                conn.settimeout(3)
                conn.connect(str(self.qmp_sock))
                stream = conn.makefile("rwb")
                stream.readline()
                for cmd in ("qmp_capabilities", "system_powerdown"):
                    stream.write(json.dumps({"execute": cmd}).encode() + b"\n")
                    stream.flush()
                    while True:
                        resp = json.loads(stream.readline())
                        if "return" in resp or "error" in resp:
                            break
            proc.wait(timeout=90)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def build_base(
        self,
        *,
        settings: dict[str, Any] | None = None,
        start_after_build: bool = False,
    ) -> None:
        with self._lock:
            if self._state != "stopped" and self._state != "error":
                raise ValueError(f"Cannot build base while VM is {self._state}")
            if not Path("/dev/kvm").exists():
                raise ValueError("/dev/kvm is not available in this container")
            if settings is not None:
                self._save_first_use_settings(settings)
            state_updates = {"onboarding_state": "active"}
            if settings is not None and "autostart" not in self._read_state():
                state_updates["autostart"] = True
            self._write_state(state_updates)
            self._state = "building"
            self._error = None
            self._stop_event.clear()

        def _run() -> None:
            try:
                if start_after_build:
                    with _BASE_IMAGE_DOWNLOAD_LOCK:
                        base_image = download_prebuilt_base_image(
                            self.images_dir, log=self.log,
                        )
                    if base_image is None:
                        raise RuntimeError(
                            "Could not download the published base image required for setup."
                        )
                elif not self.base_image_path().is_file():
                    with _BASE_IMAGE_DOWNLOAD_LOCK:
                        base_image = download_prebuilt_base_image(
                            self.images_dir, log=self.log,
                        )
                else:
                    base_image = None
                if base_image is None:
                    build_base_image(
                        self.images_dir,
                        log=self.log,
                        stop_event=self._stop_event,
                    )
                if start_after_build:
                    self.log("VM image build complete; starting the VM.")
                    self.start(after_build=True)
                else:
                    with self._lock:
                        self._state = "stopped"
            except Exception as exc:
                self.log(f"ERROR: {exc}")
                with self._lock:
                    self._state = "error"
                    self._error = str(exc)

        self._worker = threading.Thread(target=_run, name=f"vm-build-{self.name}", daemon=True)
        self._worker.start()

    def start(
        self,
        *,
        after_build: bool = False,
        settings: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            if self._state not in ("stopped", "error") and not (after_build and self._state == "building"):
                raise ValueError(f"Cannot start VM while state is {self._state}")
            if not Path("/dev/kvm").exists():
                raise ValueError("/dev/kvm is not available in this container")
            if settings is not None:
                self._save_first_use_settings(settings)
                state_updates = {"onboarding_state": "active"}
                if "autostart" not in self._read_state():
                    state_updates["autostart"] = True
                self._write_state(state_updates)
            res = self.settings()
            if not self.base_image_path().is_file():
                raise ValueError("Base image does not exist yet; build the base image first.")
            self._state = "booting"
            self._error = None
            self._stop_event.clear()

        def _run() -> None:
            proc: subprocess.Popen[str] | None = None
            try:
                self._ensure_disks(res)
                self._ensure_runner_key_and_seed()
                self.qmp_sock.unlink(missing_ok=True)
                self._ssh_port = _pick_free_port()
                qemu_cmd = [
                    "qemu-system-x86_64",
                    "-enable-kvm",
                    "-machine", "q35",
                    "-cpu", "host",
                    "-name", f"yolodesk-{self.name}",
                    "-m", f"{res['ram_gb']}G",
                    "-smp", str(res["cpus"]),
                    "-drive", f"file={self.system_disk},format=qcow2,if=virtio",
                    "-drive", f"file={self.data_disk},format=qcow2,if=virtio",
                    "-drive", f"file={self.seed_iso},format=raw,media=cdrom,readonly=on",
                    "-nic", f"user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:{self._ssh_port}-:22",
                    "-qmp", f"unix:{self.qmp_sock},server=on,wait=off",
                    "-display", "none",
                    "-serial", "none",
                    "-no-reboot",
                ]
                self.log(f"Booting VM {self.name} ({res['cpus']} CPUs, {res['ram_gb']} GiB RAM)...")
                proc = subprocess.Popen(qemu_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                with self._lock:
                    self._proc = proc

                deadline = time.monotonic() + 300
                while not self._stop_event.is_set():
                    if proc.poll() is not None:
                        err = (proc.stderr.read() if proc.stderr else "").strip()
                        raise RuntimeError(f"QEMU exited ({proc.returncode}): {err}")
                    probe = subprocess.run(
                        self._ssh_base_cmd() + ["test -f /var/lib/cloud/instance/boot-finished"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
                    )
                    if probe.returncode == 0:
                        break
                    if time.monotonic() > deadline:
                        raise TimeoutError("Timed out waiting for VM SSH / cloud-init")
                    time.sleep(2)

                if self._stop_event.is_set():
                    return

                with self._lock:
                    self._state = "provisioning"
                self.log("VM booted; mounting persistent data disk & provisioning...")
                self._remote("cloud-init status --wait", timeout=60)
                self._remote("sudo bash -s", input_data=_persist_mount_script().encode(), timeout=120)
                self.sync_user_identity()
                self.restore_agent_credentials()
                self.setup_gh_git()
                self.fill_git_identity()
                self._remote("sudo bash -s", input_data=_tmux_setup_script().encode(), timeout=60)

                boot_steps = self._boot_steps(res)
                self.log(f"Running {len(boot_steps)} boot steps in parallel...")
                run_steps_ordered(
                    boot_steps,
                    lambda step: self._remote(
                        "sudo bash -s", input_data=_boot_step_script(step).encode(), timeout=300),
                    phase="boot", log=self.log,
                )

                copilot_error = self.sync_copilot_login()
                if copilot_error:
                    self.log(f"WARNING: Copilot sign-in failed: {copilot_error}")

                self._upload_guest_agent()
                self._remote("sudo bash -s", input_data=_agent_defaults_script().encode(), timeout=60)
                agent_script = _agent_setup_script(self.name, self.internal_port, self.internal_token)
                self._remote("sudo bash -s", input_data=agent_script.encode(), timeout=90)

                with self._lock:
                    self._state = "ready"
                    self._prev_cpu = None
                    self._stats = None
                self.log(f"VM {self.name} ready (hostname={self.hostname}).")
                threading.Thread(target=self.sync_copilot_login, name=f"vm-copilot-{self.name}", daemon=True).start()
                threading.Thread(target=self.fill_git_identity, name=f"vm-git-{self.name}", daemon=True).start()
                if self.get_repos():
                    self.start_repo_sync()

                next_stats = 0.0
                while not self._stop_event.is_set() and proc.poll() is None:
                    now_m = time.monotonic()
                    if now_m >= next_stats:
                        self._collect_stats()
                        next_stats = now_m + 5.0
                    time.sleep(0.5)
                if not self._stop_event.is_set() and proc.returncode:
                    raise RuntimeError(f"QEMU exited unexpectedly with status {proc.returncode}")
            except Exception as exc:
                self.log(f"ERROR: {exc}")
                with self._lock:
                    self._state = "error"
                    self._error = str(exc)
            finally:
                if proc is not None:
                    self._qmp_powerdown(proc)
                with self._lock:
                    self._proc = None
                    self._stats = None
                    self._prev_cpu = None
                    if self._state != "error":
                        self._state = "stopped"
                self.log(f"VM {self.name} stopped.")

        self._worker = threading.Thread(target=_run, name=f"vm-run-{self.name}", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self.cancel_login()
        with self._lock:
            was_running = self._state in ("booting", "provisioning", "ready")
            if was_running:
                self._state = "stopping"
        if was_running:
            self.log(f"Stopping VM {self.name}...")
        try:
            self.backup_agent_credentials()
        except Exception:
            pass
        self._stop_event.set()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=100)

    def kill(self) -> None:
        """Stop QEMU at once, for a VM whose disks are about to be deleted."""
        self._stop_event.set()
        self.cancel_login()
        worker = self._worker
        deadline = time.monotonic() + 30
        while worker is not None and worker.is_alive() and time.monotonic() < deadline:
            with self._lock:
                proc = self._proc
            if proc is not None and proc.poll() is None:
                proc.kill()
            worker.join(timeout=0.2)

    def restart(self) -> None:
        self.stop()
        self.start()

    def reset_system(self) -> None:
        self.stop()
        with self._lock:
            self.system_disk.unlink(missing_ok=True)
            self.seed_iso.unlink(missing_ok=True)
            self.known_hosts.unlink(missing_ok=True)
            self._error = None
            self._state = "stopped"
        self.log("Reset system disk (system.qcow2); persistent data.qcow2 preserved.")

    def reset_data(self) -> None:
        self.stop()
        with self._lock:
            self.data_disk.unlink(missing_ok=True)
            self._error = None
            self._state = "stopped"
        self.log("Reset user data disk (data.qcow2); Yolodesk secrets/auth vault preserved.")


class VMManager:
    """Registry of managed QEMU VMs inside Yolodesk."""

    def __init__(
        self,
        data_dir: Path,
        *,
        runtime_dir: Path | None = None,
        guest_agent_dir: Path | None = None,
        internal_port: int = 8788,
    ) -> None:
        self.data_dir = data_dir
        self.runtime_dir = runtime_dir or Path("/run/yolodesk/vms")
        self.guest_agent_dir = guest_agent_dir or (Path(__file__).resolve().parent / "guest")
        self.internal_port = internal_port
        self._lock = threading.RLock()
        self._vms: dict[str, ManagedVM] = {}

    def prefetch_base_image(self) -> None:
        """Fetch the default VM's published base image in the background."""
        vm = self.get()
        if vm.base_image_path().is_file():
            return

        def _prefetch() -> None:
            try:
                with _BASE_IMAGE_DOWNLOAD_LOCK:
                    if not vm.base_image_path().is_file():
                        download_prebuilt_base_image(vm.images_dir, log=vm.log)
            except (OSError, ValueError) as exc:
                vm.log(f"Could not prefetch published base image: {exc}")

        threading.Thread(
            target=_prefetch,
            name=f"vm-prefetch-{vm.name}",
            daemon=True,
        ).start()

    def get(self, name: str = DEFAULT_VM_NAME) -> ManagedVM:
        with self._lock:
            vm = self._vms.get(name)
            if vm is None:
                vm = ManagedVM(
                    name,
                    data_dir=self.data_dir,
                    runtime_dir=self.runtime_dir,
                    guest_agent_dir=self.guest_agent_dir,
                    internal_port=self.internal_port,
                )
                self._vms[name] = vm
            return vm

    def hostname_for_internal_token(self, token: str) -> str | None:
        if not token:
            return None
        with self._lock:
            vms = list(self._vms.values())
        for vm in vms:
            if secrets.compare_digest(vm.internal_token, token):
                return vm.hostname
        return None

    def valid_internal_token(self, token: str) -> bool:
        return self.hostname_for_internal_token(token) is not None

    def autostart_vms(self) -> None:
        """Start any configured VMs that have autostart enabled."""
        vms_root = self.data_dir / "vms"
        names = [DEFAULT_VM_NAME]
        if vms_root.is_dir():
            for child in sorted(vms_root.iterdir()):
                if child.is_dir() and re.fullmatch(VM_NAME_PATTERN, child.name) and child.name not in names:
                    names.append(child.name)
        for name in names:
            state_file = vms_root / name / "state.json"
            if not state_file.is_file():
                continue
            vm = self.get(name)
            if not vm.get_autostart():
                continue
            try:
                vm.start()
            except ValueError as exc:
                vm.log(f"Auto-start skipped: {exc}")

    def kill_all(self) -> None:
        with self._lock:
            vms = list(self._vms.values())
        for vm in vms:
            vm.kill()

    def shutdown_all(self) -> None:
        with self._lock:
            vms = list(self._vms.values())
        for vm in vms:
            vm.stop()
