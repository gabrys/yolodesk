"""End-to-end first-use setup: a real browser, the real server image and a real QEMU VM.

Opt-in, see "Tests" in ../README.md. Yolodesk runs in a throwaway Docker container, so
its VM state and QEMU process go away with it. The published base image passes through a
proxy that can hold or fail the download, and in the VM a script stands in for the
GitHub CLI.
"""

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
import uuid

from browser import BROWSERS, Browser, find_browser, mobile_browser, wait_for

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_IMAGE_RELEASE_URL = "https://github.com/gabrys/yolodesk/releases/download/base-image"

IMAGE_BUILD_TIMEOUT = 15 * 60
VM_READY_TIMEOUT = 30 * 60  # includes downloading the published base image

# Small enough for a modest host, and different from the UI's default.
VM_RAM_GB = 2
MINICPM_MIN_RAM_GB = 16
GIB_IN_KIB = 1024 ** 2

# Records every title and description the setup card shows, however briefly, also across
# reloads.
RECORD_CARD_JS = """
if (location.protocol.startsWith('http')) new MutationObserver(() => {
  const card = document.getElementById('setup-onboarding');
  const title = card?.querySelector('h2')?.textContent;
  if (!title) return;
  const history = JSON.parse(sessionStorage.setupCardHistory || '[]');
  const entry = [title, card.querySelector('p.meta')?.textContent || ''];
  if (JSON.stringify(history.at(-1)) !== JSON.stringify(entry)) {
    sessionStorage.setupCardHistory = JSON.stringify([...history, entry]);
  }
}).observe(document, { childList: true, subtree: true });
"""
CARD_HISTORY_JS = "JSON.parse(sessionStorage.setupCardHistory || '[]')"

GITHUB_LOGIN = "octo-test"
GITHUB_REPO = "hello-yolodesk"
GITHUB_CODE = "ABCD-1234"

# Goes to /opt/yolodesk/bin, ahead of the real gh. Creating ~/github-approved stands for
# entering the code on github.com.
FAKE_GH = f"""#!/bin/bash
hosts=~/.config/gh/hosts.yml
if [ "$1 $2" != "auth login" ] && [ ! -e "$hosts" ]; then
  echo "You are not logged into any GitHub hosts." >&2
  exit 1
fi
case "$1 $2" in
  "auth login")
    read -rp "? Authenticate Git with your GitHub credentials? (Y/n) " _
    echo "! First copy your one-time code: {GITHUB_CODE}"
    read -rp "Press Enter to open https://github.com/login/device in your browser... " _
    until [ -e ~/github-approved ]; do sleep 0.5; done
    mkdir -p ~/.config/gh
    printf 'github.com:\\n    oauth_token: test-token\\n    user: {GITHUB_LOGIN}\\n' > "$hosts"
    echo "Logged in as {GITHUB_LOGIN}" ;;
  "auth setup-git") ;;
  "auth token") echo test-token ;;
  "auth status") echo "Logged in to github.com account {GITHUB_LOGIN} ($hosts)" ;;
  "api user") echo '{{"login": "{GITHUB_LOGIN}", "id": 123, "name": "Octo Test"}}' ;;
  "repo list") echo '[{{"nameWithOwner": "{GITHUB_LOGIN}/{GITHUB_REPO}", "isPrivate": true, "description": ""}}]' ;;
  "repo clone") git init -q "$4" && git -C "$4" remote add origin "https://github.com/$3.git" ;;
  *) echo "fake gh: unexpected arguments: $*" >&2; exit 1 ;;
esac
"""

SETUP_VIEW_JS = """
(() => {
  const card = document.getElementById('setup-onboarding');
  const slider = document.getElementById('setup-ram');
  return {
    path: location.pathname,
    first_use: Boolean(card?.textContent.includes('First-use setup')),
    title: card?.querySelector('h2')?.textContent || '',
    buttons: [...(card?.querySelectorAll('button') || [])].map(button => button.textContent),
    ram: slider && Number(slider.value),
    ram_max: slider && Number(slider.max),
    ram_label: document.getElementById('setup-ram-value')?.textContent || '',
    agents: Object.fromEntries([...document.querySelectorAll('[id^=setup-agent-]')].map(input =>
      [input.id.replace('setup-agent-', ''), { checked: input.checked, disabled: input.disabled }])),
  };
})()
"""


def docker(*args: str, timeout: float = 60, stdin: str = "") -> str:
    proc = subprocess.run(["docker", *args], input=stdin, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed ({proc.returncode}):\n{proc.stdout}{proc.stderr}")
    return proc.stdout.strip()


class BaseImageProxy:
    """Serves the published base image to the container, when the test lets it."""

    def __init__(self, address: str) -> None:
        self.failing = False
        self.requested = threading.Event()
        self.released = threading.Event()
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if proxy.failing:
                    self.send_error(503)
                    return
                proxy.requested.set()
                proxy.released.wait()
                with urllib.request.urlopen(BASE_IMAGE_RELEASE_URL + self.path, timeout=60) as upstream:
                    self.send_response(200)
                    self.send_header("Content-Length", upstream.headers["Content-Length"])
                    self.end_headers()
                    try:
                        shutil.copyfileobj(upstream, self.wfile, 1 << 20)
                    except ConnectionError:
                        pass  # the container is gone

            def log_message(self, *_args) -> None:
                pass

        self._server = ThreadingHTTPServer((address, 0), Handler)
        self.url = f"http://{address}:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.released.set()
        self._server.shutdown()
        self._server.server_close()


@contextmanager
def base_image_proxy(*, failing: bool = False):
    # Only containers can reach the bridge's address.
    address = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    proxy = BaseImageProxy(address)
    proxy.failing = failing
    try:
        yield proxy
    finally:
        proxy.close()


class Yolodesk:
    """A Yolodesk server in its own container."""

    def __init__(self, container: str) -> None:
        self.container = container
        self.find_url()

    def find_url(self) -> None:
        self.url = "http://" + docker("port", self.container, "8787/tcp").splitlines()[0]

    def get(self, path: str) -> dict:
        with urllib.request.urlopen(self.url + path, timeout=30) as response:
            return json.load(response)

    def post(self, path: str, body: dict) -> dict:
        request = urllib.request.Request(
            self.url + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def vm_status(self) -> dict:
        return self.get("/api/ui/vm")

    def restart(self) -> None:
        # Long enough for the VM to shut down cleanly. Docker then picks a new host port.
        docker("restart", "-t", "120", self.container, timeout=150)
        self.find_url()
        wait_for(self.is_up, timeout=30, what="the restarted Yolodesk server")

    def is_up(self) -> bool:
        if docker("inspect", "-f", "{{.State.Running}}", self.container) != "true":
            raise RuntimeError(f"Yolodesk exited:\n{self.logs()}")
        try:
            with urllib.request.urlopen(f"{self.url}/api/status", timeout=5) as response:
                return response.status == 200
        except OSError:
            return False

    def read_vm_file(self, name: str) -> str:
        return docker("exec", self.container, "cat", f"/data/vms/default/{name}")

    def processes(self) -> str:
        return docker("top", self.container, "-eo", "pid,args")

    def guest(self, script: str) -> str:
        """Run a script in the VM, the way Yolodesk itself gets there."""
        port = re.search(r"hostfwd=tcp:127\.0\.0\.1:(\d+)-:22", self.processes())
        if port is None:
            raise RuntimeError("QEMU is not running")
        return docker(
            "exec", "-i", self.container, "ssh", "-i", "/data/vms/default/runner.id_ed25519",
            "-o", "BatchMode=yes", "-o", "UserKnownHostsFile=/data/vms/default/known_hosts",
            "-p", port.group(1), "flynn@127.0.0.1", "bash -s",
            stdin="set -euo pipefail; export PATH=/opt/yolodesk/bin:$PATH; " + script,
        )

    def logs(self) -> str:
        proc = subprocess.run(
            ["docker", "logs", self.container],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60,
        )
        return proc.stdout


@contextmanager
def running_yolodesk(base_image_url: str):
    with tempfile.TemporaryDirectory(prefix="yolodesk-qemu-server-") as tmp_str:
        tmp = Path(tmp_str)
        context = tmp / "context"
        for name in ("yolodesk", "yolodesk-agent"):
            shutil.copytree(REPO_ROOT / name, context / name, ignore=shutil.ignore_patterns("__pycache__"))
        # The image ships the Android app, which this test does not use.
        apk = context / "yolodesk-apk" / "dist" / "yolodesk.apk"
        apk.parent.mkdir(parents=True)
        apk.touch()
        iid_file = tmp / "image-id"
        docker(
            "build", "--iidfile", str(iid_file), "-f", str(context / "yolodesk" / "Dockerfile"), str(context),
            timeout=IMAGE_BUILD_TIMEOUT,
        )
        image = iid_file.read_text(encoding="utf-8").strip()

        run_args = ["--device", "/dev/kvm", "-p", "127.0.0.1::8787", "-v", "/data",
                    "-e", f"YOLODESK_BASE_IMAGE_RELEASE_URL={base_image_url}"]
        # The slider ends at the host's memory. On a small host, report more, so that
        # MiniCPM5's limit is within reach; the VM itself is started with VM_RAM_GB.
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8").splitlines(keepends=True)
        if int(meminfo[0].split()[1]) < (MINICPM_MIN_RAM_GB + 1) * GIB_IN_KIB:
            fake_meminfo = tmp / "meminfo"
            fake_meminfo.write_text(
                f"MemTotal: {(MINICPM_MIN_RAM_GB + 1) * GIB_IN_KIB} kB\n" + "".join(meminfo[1:]), encoding="utf-8",
            )
            run_args += ["--mount", f"type=bind,src={fake_meminfo},dst=/proc/meminfo,readonly"]

        container = ""
        try:
            container = docker("create", *run_args, image)
            docker("start", container)
            server = Yolodesk(container)
            wait_for(server.is_up, timeout=30, what="the Yolodesk server")
            yield server
        finally:
            # Kills QEMU with the container; -v deletes the /data volume.
            if container:
                docker("rm", "-f", "-v", container)
            docker("rmi", image)


def save_failure_artifacts(server: Yolodesk, browser: Browser) -> Path:
    folder = Path(tempfile.mkdtemp(prefix="yolodesk-qemu-failure-"))
    for name, collect in {
        "screenshot.png": browser.screenshot,
        "page.html": lambda: browser.evaluate("document.documentElement.outerHTML"),
        "setup-card-history.json": lambda: json.dumps(browser.evaluate(CARD_HISTORY_JS), indent=2),
        "vm-status.json": lambda: json.dumps(server.vm_status(), indent=2),
        "server.log": server.logs,
        "processes.txt": server.processes,
    }.items():
        try:
            content = collect()
        except Exception as exc:  # keep the others
            name, content = f"{name}.error", repr(exc)
        (folder / name).write_bytes(content if isinstance(content, bytes) else str(content).encode())
    return folder


@unittest.skipUnless(
    os.environ.get("YOLODESK_RUN_QEMU_TESTS") == "1",
    "QEMU-backed tests are opt-in; set YOLODESK_RUN_QEMU_TESTS=1 to run them.",
)
class QemuOnboardingTests(unittest.TestCase):
    @contextmanager
    def _yolodesk_and_browser(self, base_image_url: str):
        # Asked for explicitly, so a missing tool is a failure and not another skip.
        executable = find_browser()
        self.assertIsNotNone(executable, f"None of these browsers is installed: {', '.join(BROWSERS)}")
        self.assertTrue(Path("/dev/kvm").exists(), "/dev/kvm is not available")
        with (
            running_yolodesk(base_image_url) as server,
            mobile_browser(executable, init_script=RECORD_CARD_JS) as browser,
        ):
            try:
                yield server, browser
            except BaseException as exc:
                exc.add_note(f"Logs and a screenshot are in {save_failure_artifacts(server, browser)}")
                raise

    def test_first_use_setup_builds_and_starts_vm(self):
        """The whole setup, with the base image not there yet: "Build & start VM"."""
        with (
            base_image_proxy(failing=True) as images,
            self._yolodesk_and_browser(images.url) as (server, browser),
        ):
            self._open_first_use_options(server, browser)
            self._check_minicpm_needs_ram(browser)
            self._choose_options(browser)
            self._check_failed_download_keeps_choices(browser)

            images.failing = False
            browser.evaluate("sessionStorage.removeItem('setupCardHistory')")
            browser.click("#setup-onboarding button", "Build & start VM")
            self.assertTrue(images.requested.wait(30), "The base image was not requested")
            self._check_reload_keeps_step(server, browser, "building", "Building the VM image")
            images.released.set()
            self._wait_for_vm(server, "provisioning")
            self._check_reload_keeps_step(server, browser, "provisioning", "Installing the selected tools")
            self._wait_for_vm(server, "ready")
            self._wait_for_title(browser, "Connect GitHub")
            self._check_went_straight_to_github(browser)
            self._check_vm_matches_choices(server)

            boot_id = server.guest("touch ~/survives-restart; cat /proc/sys/kernel/random/boot_id")
            server.restart()
            self._wait_for_vm(server, "ready")
            self.assertNotEqual(
                server.guest("ls ~/survives-restart >/dev/null; cat /proc/sys/kernel/random/boot_id"), boot_id,
            )
            self._check_vm_matches_choices(server)
            self._check_submitted_script(server)
            browser.open(f"{server.url}/setup")
            self._wait_for_title(browser, "Connect GitHub")

            self._connect_github(server, browser)
            self._create_first_project(server, browser)
            self._check_session(server, browser)
            self._check_rules_export(server, browser)
            self._change_vm_settings(server, browser)

    def test_first_use_options_apply_to_prefetched_image(self):
        """The base image is there before the page is opened: "Start VM"."""
        with base_image_proxy() as images, self._yolodesk_and_browser(images.url) as (server, browser):
            images.released.set()
            wait_for(
                lambda: server.vm_status()["base_exists"],
                timeout=VM_READY_TIMEOUT, what="the prefetched base image", interval=1,
            )
            self._open_first_use_options(server, browser)
            self._choose_options(browser)
            browser.click("#setup-onboarding button", "Start VM")
            self._wait_for_title(browser, "Preparing your VM")
            # The other test covers the rest of the boot.
            wait_for(lambda: "qemu-system-x86_64" in server.processes(), timeout=60, what="QEMU")
            self._check_saved_choices(server)

    def _wait_for_vm(self, server: Yolodesk, state: str) -> None:
        def reached() -> bool:
            status = server.vm_status()
            if status["state"] == "error":
                self.fail(f"VM setup failed: {status['error']}\n" + "\n".join(status["logs"]))
            return status["state"] == state

        wait_for(reached, timeout=VM_READY_TIMEOUT, what=f"the VM to be {state}", interval=0.5)

    def _wait_for_title(self, browser: Browser, title: str, timeout: float = 30) -> None:
        wait_for(
            lambda: browser.evaluate(SETUP_VIEW_JS)["title"] == title, timeout=timeout, what=f"the step {title!r}",
        )

    def _wait_for_polls(self, browser: Browser, count: int) -> None:
        polls_js = (
            "performance.getEntriesByType('resource')"
            ".filter(entry => new URL(entry.name).pathname === '/api/ui/vm').length"
        )
        target = browser.evaluate(polls_js) + count
        wait_for(lambda: browser.evaluate(polls_js) >= target, timeout=30, what=f"{count} VM status polls")

    def _open_first_use_options(self, server: Yolodesk, browser: Browser) -> None:
        status = server.vm_status()
        self.assertEqual(status["state"], "stopped")
        self.assertEqual(status["onboarding_state"], "")
        self.assertFalse(status["system_disk_exists"])
        self.assertTrue(status["kvm_available"])

        browser.open(f"{server.url}/setup")
        wait_for(
            lambda: browser.evaluate("Boolean(document.getElementById('setup-ram'))"),
            timeout=30, what="the first-use options",
        )
        view = browser.evaluate(SETUP_VIEW_JS)
        self.assertTrue(view["first_use"])
        self.assertNotEqual(view["ram"], VM_RAM_GB)

    def _set_ram(self, browser: Browser, ram_gb: int) -> dict:
        browser.evaluate(f"""(() => {{
            const slider = document.getElementById('setup-ram');
            slider.value = '{ram_gb}';
            slider.dispatchEvent(new Event('input', {{ bubbles: true }}));
        }})()""")
        view = browser.evaluate(SETUP_VIEW_JS)
        self.assertEqual(view["ram"], ram_gb)
        self.assertRegex(view["ram_label"], rf"^{ram_gb} GB")
        return view

    def _check_minicpm_needs_ram(self, browser: Browser) -> None:
        """MiniCPM5 is offered from 16 GB on, and its choice survives a detour below that."""
        self.assertGreaterEqual(browser.evaluate(SETUP_VIEW_JS)["ram_max"], MINICPM_MIN_RAM_GB)
        minicpm = self._set_ram(browser, MINICPM_MIN_RAM_GB)["agents"]["minicpm"]
        self.assertEqual(minicpm, {"checked": False, "disabled": False})
        browser.evaluate("document.getElementById('setup-agent-minicpm').click()")
        minicpm = self._set_ram(browser, MINICPM_MIN_RAM_GB - 1)["agents"]["minicpm"]
        self.assertEqual(minicpm, {"checked": False, "disabled": True})
        minicpm = self._set_ram(browser, MINICPM_MIN_RAM_GB)["agents"]["minicpm"]
        self.assertEqual(minicpm, {"checked": True, "disabled": False})

    def _choose_options(self, browser: Browser) -> None:
        """Choose less RAM, Codex and the self-test model, which keeps the first boot short."""
        for agent in ("copilot", "antigravity", "claude", "nope"):
            browser.evaluate(f"document.getElementById('setup-agent-{agent}').click()")
        self._set_ram(browser, VM_RAM_GB)
        self._check_choices_shown(browser)
        # Still there more than two poll intervals later.
        self._wait_for_polls(browser, 3)
        self._check_choices_shown(browser)

    def _check_choices_shown(self, browser: Browser) -> None:
        view = browser.evaluate(SETUP_VIEW_JS)
        self.assertEqual(view["path"], "/setup")
        self.assertTrue(view["first_use"])
        self.assertEqual(view["ram"], VM_RAM_GB)
        self.assertRegex(view["ram_label"], rf"^{VM_RAM_GB} GB")
        self.assertEqual([name for name, box in view["agents"].items() if box["checked"]], ["codex", "nope"])

    def _check_failed_download_keeps_choices(self, browser: Browser) -> None:
        browser.click("#setup-onboarding button", "Build & start VM")
        wait_for(
            lambda: "Could not download the published base image" in (
                browser.evaluate("document.querySelector('#setup-onboarding .vm-msg.err')?.textContent") or ""
            ),
            timeout=30, what="the download error",
        )
        self._check_choices_shown(browser)

    def _check_reload_keeps_step(self, server: Yolodesk, browser: Browser, state: str, detail: str) -> None:
        browser.open(f"{server.url}/setup")
        self._wait_for_title(browser, "Preparing your VM")
        self.assertIn(detail, browser.evaluate("document.querySelector('#setup-onboarding p.meta').textContent"))
        self.assertEqual(server.vm_status()["state"], state)

    def _check_went_straight_to_github(self, browser: Browser) -> None:
        """Since the click, the card never fell back to an earlier step."""
        self._wait_for_polls(browser, 3)
        view = browser.evaluate(SETUP_VIEW_JS)
        self.assertEqual(view["path"], "/setup")
        self.assertTrue(view["first_use"])
        self.assertIn("Connect GitHub", view["buttons"])
        history = browser.evaluate(CARD_HISTORY_JS)
        # A reloaded page waits for its first VM status.
        titles = [title for title, _ in history if title != "Preparing setup…"]
        # Until the server answers, the click only disables the button.
        while titles[0] == "Configure your VM":
            titles.pop(0)
        steps = [title for index, title in enumerate(titles) if index == 0 or title != titles[index - 1]]
        self.assertEqual(steps, ["Preparing your VM", "Connect GitHub"], history)

    def _check_saved_choices(self, server: Yolodesk) -> None:
        status = server.vm_status()
        self.assertEqual(status["onboarding_state"], "active")
        self.assertTrue(status["autostart"])
        self.assertEqual(status["settings"]["ram_gb"], VM_RAM_GB)
        self.assertEqual(json.loads(server.read_vm_file("settings.json"))["install_agents"], ["codex", "nope"])
        self.assertRegex(server.processes(), rf"qemu-system-x86_64 .*-m {VM_RAM_GB}G ")

    def _check_vm_matches_choices(self, server: Yolodesk) -> None:
        self._check_saved_choices(server)
        self.assertFalse(server.vm_status()["github_auth_saved"])
        self.assertRegex(server.guest("codex --version </dev/null"), r"\d+\.\d+")
        self.assertEqual(server.guest("for name in copilot agy claude; do command -v $name || true; done"), "")
        # Every VM gets Pi, which runs the OpenRouter presets.
        self.assertRegex(server.guest("pi --version </dev/null 2>&1"), r"\d+\.\d+")
        ram_gb = int(server.guest("awk '/^MemTotal:/ { print $2 }' /proc/meminfo")) / GIB_IN_KIB
        self.assertTrue(VM_RAM_GB * 0.8 < ram_gb <= VM_RAM_GB, f"The VM has {ram_gb:.2f} GB of RAM")
        wait_for(
            lambda: "vm:default" in server.get("/api/ui/hosts")["active"],
            timeout=60, what="the Yolodesk Agent in the VM to report",
        )

    def _check_submitted_script(self, server: Yolodesk) -> None:
        """`yscript` in the VM reaches the server through the agent, and runs what was accepted."""
        server.guest(
            "echo 'import sys; print(\"accepted\", sys.argv[1:])' > /tmp/demo.py; "
            "nohup yscript review /tmp/demo.py > /tmp/review.log 2>&1 < /dev/null &"
        )

        def submitted() -> list[dict]:
            return [item for item in server.get("/api/ui/state")["pending"] if item["tool"] == "yscript"]

        # No reviewer CLI is signed in, so the script shows up without a verdict.
        request, = wait_for(submitted, timeout=80, what="the submitted script")
        self.assertIn("invalid ID", server.guest(f"yscript get {request['review_id']} 2>&1 || true"))
        server.post(f"/api/ui/requests/{request['id']}/decision", {"decision": "approved"})
        wait_for(
            lambda: "ACCEPTED" in server.guest("cat /tmp/review.log"), timeout=30, what="yscript to report the decision",
        )
        script, = server.get("/api/ui/state")["scripts"]
        run = f"python3 -I <(yscript get {script['id']}) 'a b'"
        self.assertEqual(server.guest(f"echo 'print(1)' > /tmp/demo.py; {run}"), "accepted ['a b']")

    def _check_rules_export(self, server: Yolodesk, browser: Browser) -> None:
        server.post("/api/ui/rules", {"kind": "command_prefix", "tool": "run", "action": "allow", "prefix": "zed *"})
        browser.open(f"{server.url}/rules")
        wait_for(
            lambda: browser.evaluate(
                "[...document.querySelectorAll('.rules-nav button')].some(item => item.textContent === 'Export rules')"
            ),
            timeout=30, what="the export button",
        )
        browser.evaluate("writeClipboard = async text => { window.copiedText = text; }; null")
        browser.click(".rules-nav button", "Export rules")
        browser.evaluate("copyRulesExport()")
        state = server.get("/api/ui/state")
        exported = [{key: value for key, value in rule.items() if key != "recent_hits"} for rule in state["rules"]
                    if not rule.get("bundled")]
        self.assertTrue(exported)
        copied = [json.loads(line) for line in browser.evaluate("window.copiedText").splitlines()]
        self.assertCountEqual(copied, exported)
        browser.click("#rules-export-dialog button", "Close")
        script, = state["scripts"]  # accepted earlier, and not part of the export

        # The script in a command links to its code here.
        command = f"python3 -I <(yscript get {script['id']}) --flag"
        folded = f"document.querySelector('#rule-script-{script['id']} details').open"
        self.assertFalse(browser.evaluate(folded))
        browser.evaluate(f"document.body.insertAdjacentHTML('beforeend', linkScripts(esc({json.dumps(command)})))")
        browser.click("body > a", f"<(yscript get {script['id']})")
        self.assertTrue(browser.evaluate(folded))

    def _connect_github(self, server: Yolodesk, browser: Browser) -> None:
        server.guest(
            f"echo {base64.b64encode(FAKE_GH.encode()).decode()} | base64 -d > /tmp/gh; "
            "sudo install -m 0755 /tmp/gh /opt/yolodesk/bin/gh"
        )
        browser.click("#setup-onboarding button", "Connect GitHub")
        wait_for(
            lambda: browser.evaluate("document.querySelector('#vm-login-box .vm-login-code')?.textContent") == GITHUB_CODE,
            timeout=30, what="the GitHub device code",
        )
        self.assertEqual(
            browser.evaluate("document.querySelector('#vm-login-box .vm-login-link').href"),
            "https://github.com/login/device",
        )
        self.assertFalse(server.vm_status()["github_auth_saved"])

        server.guest("touch ~/github-approved")
        self._wait_for_title(browser, "Configure accounts")
        self.assertTrue(server.vm_status()["github_auth_saved"])
        self.assertTrue(browser.evaluate("document.getElementById('vm-login-box').hidden"))
        browser.click("#vm-auth-card .setup-actions .approve", "Done")
        self._wait_for_title(browser, "Create your first project")
        self.assertEqual(
            server.guest("git config --global user.name; git config --global user.email"),
            f"Octo Test\n123+{GITHUB_LOGIN}@users.noreply.github.com",
        )

    def _create_first_project(self, server: Yolodesk, browser: Browser) -> None:
        repo = f"{GITHUB_LOGIN}/{GITHUB_REPO}"
        wait_for(
            lambda: browser.evaluate(
                f"projectFormOnVm() && vmGithubRepos.includes({json.dumps(repo)})"
                " && !document.getElementById('setup-project').hidden"
            ),
            timeout=60, what="the project form with the VM and its GitHub repositories",
        )
        # The short name is enough, as the repository is on the account's list.
        browser.evaluate(f"document.getElementById('project-repo-input').value = {json.dumps(GITHUB_REPO)}")
        browser.click("#project-form button", "Add")
        self.assertIn(
            repo,
            " ".join(browser.evaluate("document.getElementById('project-repo-list').textContent").split()),
        )
        browser.click("#project-form button", "Create project")
        wait_for(
            lambda: server.vm_status()["onboarding_state"] == "complete",
            timeout=180, what="the setup to complete after the VM's first full report",
        )
        wait_for(lambda: browser.evaluate("location.pathname") == "/sessions", timeout=10, what="the Sessions tab")

        # New session is right from the start: Codex is signed out, so only the self-test model is offered.
        self.assertEqual(browser.evaluate("""({
            runtimes: usage?.runtimes,
            offered: [...document.querySelectorAll('#new-session-form input[name=runtime]')]
              .filter(input => !input.closest('label').hidden).map(input => input.value),
            status: document.getElementById('new-session-agent-status').textContent,
        })"""), {"runtimes": ["codex", "pi"], "offered": ["nope"], "status": ""})

        project, = server.get("/api/ui/projects")["projects"]
        self.assertEqual(project["name"], GITHUB_REPO)
        self.assertEqual(project["hostname"], "vm:default")
        self.assertEqual(project["repos"], [repo])
        wait_for(
            lambda: [item["state"] for item in server.get("/api/ui/vm/repos")["repos"]] == ["cloned"],
            timeout=60, what="the repository to be cloned",
        )
        self.assertEqual(
            server.guest(f"git -C ~/git/{repo} remote get-url origin"), f"https://github.com/{repo}.git",
        )
        wait_for(
            lambda: "vm:default" in server.get("/api/ui/hosts")["measured"],
            timeout=180, what="the VM's first full report",
        )
        wait_for(
            lambda: browser.evaluate("usage?.runtimes?.length === 2"),
            timeout=30, what="the reported agent runtimes",
        )

        # A finished setup does not come back.
        browser.open(f"{server.url}/")
        self._wait_for_polls(browser, 1)
        self.assertEqual(browser.evaluate("location.pathname"), "/")
        self.assertTrue(server.get("/api/ui/vm/auth")["gh"]["authenticated"])

    def _save_vm_settings(self, server: Yolodesk, browser: Browser, sizes: dict, agents: list[str]) -> None:
        """Set the sizes and agents in the VM tab, and restart the VM to apply them."""
        browser.open(f"{server.url}/vm")
        wait_for(
            lambda: browser.evaluate("document.querySelector(\"#vm-settings #setup-ram\") !== null"),
            timeout=30, what="the VM settings",
        )
        browser.evaluate(f"""(() => {{
            for (const [id, value] of Object.entries({json.dumps(sizes)})) {{
                const input = document.getElementById("setup-" + id);
                input.value = value;
                input.dispatchEvent(new Event("input", {{ bubbles: true }}));
            }}
            for (const box of document.querySelectorAll("#vm-settings input[type=checkbox]")) {{
                if (box.checked !== {json.dumps(agents)}.includes(box.id.replace("setup-agent-", ""))) box.click();
            }}
        }})()""")
        browser.click("#vm-settings button", "Save settings")
        expected = {**sizes, "ram_gb": VM_RAM_GB, "install_agents": agents}
        wait_for(lambda: server.vm_status()["settings"] == expected, timeout=10, what="the VM settings to be saved")
        server.post("/api/ui/vm/restart", {"name": "default"})
        wait_for(lambda: server.vm_status()["state"] != "ready", timeout=60, what="the VM to restart")
        self._wait_for_vm(server, "ready")

    def _change_vm_settings(self, server: Yolodesk, browser: Browser) -> None:
        """Make the VM bigger, and remove its agents and add one back."""
        self.assertIn("nope", server.get("/api/ui/usage")["local_models"])
        server.guest("mkdir -p ~/.codex && touch ~/.codex/kept")
        sizes = {"cpus": 2, "system_disk_gb": 90, "data_disk_gb": 130}
        self._save_vm_settings(server, browser, sizes, [])
        self.assertEqual(server.guest("nproc"), "2")
        for path, size_gb in (("/", 90), ("/persist", 130)):
            total_gb = int(server.guest(f"df --output=size -B1M {path} | tail -1")) / 1024
            self.assertTrue(size_gb * 0.95 < total_gb <= size_gb, f"{path} has {total_gb:.1f} GB")
        self.assertEqual(server.guest("command -v codex || true"), "")
        wait_for(
            lambda: (usage := server.get("/api/ui/usage"))["local_models"] == [] and usage["runtimes"] == ["pi"],
            timeout=120, what="the removed agents to go",
        )

        self._save_vm_settings(server, browser, sizes, ["codex"])
        self.assertRegex(server.guest("codex --version </dev/null"), r"\d+\.\d+")
        server.guest("test -e ~/.codex/kept")

    def _check_session(self, server: Yolodesk, browser: Browser) -> None:
        """Start, close, reopen and delete a session of the self-test model."""
        browser.open(f"{server.url}/sessions")
        wait_for(
            lambda: browser.evaluate("document.readyState === \"complete\" && Boolean(state.projects?.length)"),
            timeout=30, what="the Sessions tab to load",
        )
        # The new project may be picked already, and picking it again would clear the filter.
        project_key = json.dumps(GITHUB_REPO.lower())
        browser.evaluate(
            f"if (activeSessionProjectFilter() !== {project_key}) setSessionProjectFilter({project_key})")
        wait_for(
            lambda: browser.evaluate(
                "document.querySelector('#new-session-form input[name=runtime]:checked')?.value"
            ) == "nope",
            timeout=30, what="the self-test model to be selected",
        )
        browser.evaluate("""(() => {
            const field = document.getElementById('new-session-prompt');
            field.value = 'Please say yes';
            field.dispatchEvent(new Event('input', { bubbles: true }));
        })()""")
        browser.click("#new-session-create-btn", "Create")

        def session(running: bool = True) -> dict | None:
            return next((row for row in server.get("/api/ui/sessions")["sessions"]
                         if row["runtime"] == "pi" and row.get("session_id") and row["name"] == "Please say yes"
                         and bool(row.get("tmux_pane")) == running
                         and (not running or row.get("activity") == "ready")), None)

        def replies(identifier: str) -> list[str]:
            lines = server.guest(f"cat ~/.pi/agent/sessions/*/*_{identifier}.jsonl").splitlines()
            messages = [entry["message"] for entry in map(json.loads, lines) if entry["type"] == "message"]
            return [part["text"] for message in messages if message["role"] == "assistant"
                    for part in message["content"]]

        def act(row: dict, action: str, **fields) -> None:
            job = uuid.uuid4().hex
            server.post("/api/ui/sessions/launch", {
                "id": job, "action": action, "runtime": "pi", "session_id": row["session_id"], **fields,
            })
            result = wait_for(
                lambda: (found := server.get(f"/api/ui/sessions/launch/{job}"))["state"] == "finished" and found,
                timeout=60, what=f"the agent to {action} the session",
            )
            self.assertNotIn("error", result, f"The agent could not {action} the session")

        row = wait_for(session, timeout=90, what="the session to answer")
        identifier = row["session_id"]
        workspace = f"/home/flynn/yolo/{identifier}"
        metadata = {
            "agent_preset": "nope", "directories": [f"~/git/{GITHUB_LOGIN}/{GITHUB_REPO}"], "model": "nope",
            "project": GITHUB_REPO, "workspace": workspace,
        }
        self.assertEqual((row["cwd"], row["metadata"]), ("~", metadata))
        self.assertEqual(json.loads(server.guest(f"cat {workspace}/ysession.json")), metadata)
        self.assertIn("ysession.json", server.guest("cat ~/yolo/README.md"))
        self.assertIn("worktree add", server.guest("cat ~/yolo/AGENTS.md"))
        self.assertIn(f"Session workspace: {workspace}", server.guest(f"cat ~/.pi/agent/sessions/*/*_{identifier}.jsonl"))
        self.assertEqual(len(replies(identifier)), 1)
        self.assertTrue(replies(identifier)[0])

        act(row, "close", pane=row["tmux_pane"])
        row = wait_for(lambda: session(running=False), timeout=60, what="the session to close")
        self.assertEqual(row["metadata"], metadata)
        act(row, "resume", prompt="Are you sure?")
        wait_for(lambda: len(replies(identifier)) == 2, timeout=60, what="the reopened session to answer")
        row = wait_for(session, timeout=60, what="the reopened session")
        self.assertEqual((row["session_id"], row["metadata"]), (identifier, metadata))

        act(row, "close", pane=row["tmux_pane"])
        row = wait_for(lambda: session(running=False), timeout=60, what="the session to close again")
        act(row, "delete_recent")
        wait_for(
            lambda: identifier not in [item.get("session_id") for item in server.get("/api/ui/sessions")["sessions"]],
            timeout=60, what="the deleted session to leave the list",
        )


if __name__ == "__main__":
    unittest.main()
