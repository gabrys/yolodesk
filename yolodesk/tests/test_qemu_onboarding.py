"""End-to-end first-use setup: a real browser, the real server image and a real QEMU VM.

Opt-in, see "Tests" in ../README.md. Yolodesk runs in a throwaway Docker container, so
its VM state and QEMU process go away with it. Chromium is driven over its DevTools
pipe, which needs nothing outside the standard library. The published base image passes
through a proxy that can hold or fail the download, and in the VM a script stands in
for the GitHub CLI.
"""

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_IMAGE_RELEASE_URL = "https://github.com/gabrys/yolodesk/releases/download/base-image"
BROWSERS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")

IMAGE_BUILD_TIMEOUT = 15 * 60
VM_READY_TIMEOUT = 30 * 60  # includes downloading the published base image

# Small enough for a modest host, and different from the UI's default.
VM_RAM_GB = 2
MAPLE_MIN_RAM_GB = 8
GIB_IN_KIB = 1024 ** 2

# Chromium expects DevTools commands on fd 3 and answers on fd 4. The pipes are first
# moved out of the way, as they may themselves have been given those numbers.
BROWSER_LAUNCHER = """
import fcntl, os, sys
fds = [fcntl.fcntl(int(fd), fcntl.F_DUPFD_CLOEXEC, 10) for fd in sys.argv[1:3]]
os.dup2(fds[0], 3)
os.dup2(fds[1], 4)
os.execv(sys.argv[3], sys.argv[3:])
"""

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


def wait_for(probe, *, timeout: float, what: str, interval: float = 0.25):
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value:
            return value
        if time.monotonic() > deadline:
            raise TimeoutError(f"Timed out after {timeout:.0f}s waiting for {what}")
        time.sleep(interval)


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
        # Maple's limit is within reach; the VM itself is started with VM_RAM_GB.
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8").splitlines(keepends=True)
        if int(meminfo[0].split()[1]) < (MAPLE_MIN_RAM_GB + 1) * GIB_IN_KIB:
            fake_meminfo = tmp / "meminfo"
            fake_meminfo.write_text(
                f"MemTotal: {16 * GIB_IN_KIB} kB\n" + "".join(meminfo[1:]), encoding="utf-8",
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


class Browser:
    """One Chromium page, controlled over --remote-debugging-pipe."""

    def __init__(self, write_fd: int, read_fd: int) -> None:
        self._write_fd = write_fd
        self._read_fd = read_fd
        self._buffer = b""
        self._next_id = 0
        self._session: str | None = None
        target = self.call("Target.createTarget", url="about:blank")["targetId"]
        self._session = self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]

    def call(self, method: str, **params) -> dict:
        self._next_id += 1
        message = {"id": self._next_id, "method": method, "params": params}
        if self._session:
            message["sessionId"] = self._session
        data = json.dumps(message).encode() + b"\0"
        while data:
            data = data[os.write(self._write_fd, data):]
        deadline = time.monotonic() + 30
        while True:
            reply = self._read_message(deadline, method)
            if reply.get("id") != self._next_id:
                continue  # an event
            if "error" in reply:
                raise RuntimeError(f"{method}: {reply['error']}")
            return reply["result"]

    def _read_message(self, deadline: float, method: str) -> dict:
        while b"\0" not in self._buffer:
            ready, _, _ = select.select([self._read_fd], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                raise TimeoutError(f"Chromium did not answer {method}")
            chunk = os.read(self._read_fd, 1 << 16)
            if not chunk:
                raise RuntimeError("Chromium exited")
            self._buffer += chunk
        message, self._buffer = self._buffer.split(b"\0", 1)
        return json.loads(message)

    def evaluate(self, expression: str):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(f"JavaScript failed: {result['exceptionDetails']}")
        return result["result"].get("value")

    def open(self, url: str) -> None:
        """Load a page; for the one already open this is a reload."""
        result = self.call("Page.navigate", url=url)
        if result.get("errorText"):
            raise RuntimeError(f"Could not open {url}: {result['errorText']}")

    def click(self, selector: str, text: str) -> None:
        self.evaluate(f"""(() => {{
            const button = [...document.querySelectorAll({json.dumps(selector)})]
              .find(item => item.textContent.trim() === {json.dumps(text)} && !item.disabled);
            if (!button) throw new Error('No enabled button: ' + {json.dumps(text)});
            button.click();
        }})()""")

    def screenshot(self) -> bytes:
        return base64.b64decode(self.call("Page.captureScreenshot", format="png")["data"])


@contextmanager
def mobile_browser(executable: str):
    with tempfile.TemporaryDirectory(prefix="yolodesk-qemu-browser-", ignore_cleanup_errors=True) as profile:
        child_read, write_fd = os.pipe()
        read_fd, child_write = os.pipe()
        args = [
            executable, "--headless=new", "--remote-debugging-pipe", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check", "--disable-gpu",
        ]
        if os.geteuid() == 0:
            args.append("--no-sandbox")  # Chromium refuses to run as root otherwise
        try:
            proc = subprocess.Popen(
                [sys.executable, "-c", BROWSER_LAUNCHER, str(child_read), str(child_write), *args],
                pass_fds=(child_read, child_write),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        finally:
            os.close(child_read)
            os.close(child_write)
        try:
            browser = Browser(write_fd, read_fd)
            browser.call(
                "Emulation.setDeviceMetricsOverride",
                width=390, height=844, deviceScaleFactor=2, mobile=True,
            )
            browser.call("Emulation.setTouchEmulationEnabled", enabled=True)
            browser.call("Page.enable")
            browser.call("Page.addScriptToEvaluateOnNewDocument", source=RECORD_CARD_JS)
            yield browser
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            os.close(write_fd)
            os.close(read_fd)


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
        executable = next(filter(None, map(shutil.which, BROWSERS)), None)
        self.assertIsNotNone(executable, f"None of these browsers is installed: {', '.join(BROWSERS)}")
        self.assertTrue(Path("/dev/kvm").exists(), "/dev/kvm is not available")
        with running_yolodesk(base_image_url) as server, mobile_browser(executable) as browser:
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
            self._check_maple_needs_ram(browser)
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
            self._check_rules_export(server, browser)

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

    def _check_maple_needs_ram(self, browser: Browser) -> None:
        """Maple is offered from 8 GB on, and its choice survives a detour below that."""
        self.assertGreaterEqual(browser.evaluate(SETUP_VIEW_JS)["ram_max"], MAPLE_MIN_RAM_GB)
        maple = self._set_ram(browser, MAPLE_MIN_RAM_GB)["agents"]["maple"]
        self.assertEqual(maple, {"checked": False, "disabled": False})
        browser.evaluate("document.getElementById('setup-agent-maple').click()")
        maple = self._set_ram(browser, MAPLE_MIN_RAM_GB - 1)["agents"]["maple"]
        self.assertEqual(maple, {"checked": False, "disabled": True})
        maple = self._set_ram(browser, MAPLE_MIN_RAM_GB)["agents"]["maple"]
        self.assertEqual(maple, {"checked": True, "disabled": False})

    def _choose_options(self, browser: Browser) -> None:
        """Choose less RAM and only Codex, which keeps the first boot short."""
        for agent in ("copilot", "antigravity", "claude"):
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
        self.assertEqual([name for name, box in view["agents"].items() if box["checked"]], ["codex"])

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
        self.assertEqual(status["resources"]["ram_gb"], VM_RAM_GB)
        self.assertEqual(json.loads(server.read_vm_file("setup-options.json")), {"install_agents": ["codex"]})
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
        run = f"python3 -I <(yscript get {request['script_id']}) 'a b'"
        self.assertIn("not accepted", server.guest(f"{run} 2>&1 || true"))
        server.post(f"/api/ui/requests/{request['id']}/decision", {"decision": "approved"})
        wait_for(
            lambda: "ACCEPTED" in server.guest("cat /tmp/review.log"), timeout=30, what="yscript to report the decision",
        )
        self.assertEqual(server.guest(f"echo 'print(1)' > /tmp/demo.py; {run}"), "accepted ['a b']")

    def _check_rules_export(self, server: Yolodesk, browser: Browser) -> None:
        browser.open(f"{server.url}/rules")
        wait_for(
            lambda: browser.evaluate(
                "[...document.querySelectorAll('.rules-nav button')].some(item => item.textContent === 'Copy JSON')"
            ),
            timeout=30, what="the export button",
        )
        browser.evaluate("writeClipboard = async text => { window.copiedText = text; }; null")
        browser.click(".rules-nav button", "Copy JSON")
        state = server.get("/api/ui/state")
        self.assertEqual(json.loads(browser.evaluate("window.copiedText")), state["rules"])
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
        # Only after the first full report of the VM's agent, which can take a minute.
        self._wait_for_title(browser, "Create your first project", timeout=180)
        self.assertIn("vm:default", server.get("/api/ui/hosts")["measured"])
        self.assertTrue(server.vm_status()["github_auth_saved"])
        self.assertTrue(browser.evaluate("document.getElementById('vm-login-box').hidden"))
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
        browser.evaluate(f"document.getElementById('project-dir-input').value = {json.dumps(GITHUB_REPO)}")
        browser.click("#project-form button", "Add")
        self.assertIn(
            f"{repo} · clone on save", browser.evaluate("document.getElementById('project-dir-list').textContent"),
        )
        browser.click("#project-form button", "Create project")
        wait_for(
            lambda: server.vm_status()["onboarding_state"] == "complete", timeout=30, what="the setup to complete",
        )
        wait_for(lambda: browser.evaluate("location.pathname") == "/sessions", timeout=10, what="the Sessions tab")

        # New session is right from the start: Codex is signed out and nothing else is installed.
        self.assertEqual(browser.evaluate("""({
            runtimes: usage?.runtimes,
            offered: [...document.querySelectorAll('#new-session-form input[name=runtime]')]
              .filter(input => !input.closest('label').hidden).map(input => input.value),
            status: document.getElementById('new-session-agent-status').textContent,
        })"""), {"runtimes": ["codex", "pi"], "offered": [], "status": "No agent is ready yet"})

        project, = server.get("/api/ui/projects")["projects"]
        self.assertEqual(project["name"], GITHUB_REPO)
        self.assertEqual(project["hostname"], "vm:default")
        self.assertEqual(project["directories"], [f"~/git/{GITHUB_REPO}"])
        wait_for(
            lambda: [item["state"] for item in server.get("/api/ui/vm/repos")["repos"]] == ["cloned"],
            timeout=60, what="the repository to be cloned",
        )
        self.assertEqual(
            server.guest(f"git -C ~/git/{GITHUB_REPO} remote get-url origin"), f"https://github.com/{repo}.git",
        )

        # A finished setup does not come back.
        browser.open(f"{server.url}/")
        self._wait_for_polls(browser, 1)
        self.assertEqual(browser.evaluate("location.pathname"), "/")
        self.assertTrue(server.get("/api/ui/vm/auth")["gh"]["authenticated"])


if __name__ == "__main__":
    unittest.main()
