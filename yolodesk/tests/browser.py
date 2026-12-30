"""Drives a mobile-sized Chromium over its DevTools pipe, with the standard library only."""

import base64
from contextlib import contextmanager
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time

BROWSERS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")

# Chromium expects DevTools commands on fd 3 and answers on fd 4. The pipes are first
# moved out of the way, as they may themselves have been given those numbers.
BROWSER_LAUNCHER = """
import fcntl, os, sys
fds = [fcntl.fcntl(int(fd), fcntl.F_DUPFD_CLOEXEC, 10) for fd in sys.argv[1:3]]
os.dup2(fds[0], 3)
os.dup2(fds[1], 4)
os.execv(sys.argv[3], sys.argv[3:])
"""


def find_browser() -> str | None:
    return next(filter(None, map(shutil.which, BROWSERS)), None)


def wait_for(probe, *, timeout: float, what: str, interval: float = 0.25):
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value:
            return value
        if time.monotonic() > deadline:
            raise TimeoutError(f"Timed out after {timeout:.0f}s waiting for {what}")
        time.sleep(interval)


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
def mobile_browser(executable: str, *, init_script: str = ""):
    """`init_script` runs in every page before the page's own scripts."""
    with tempfile.TemporaryDirectory(prefix="yolodesk-test-browser-", ignore_cleanup_errors=True) as profile:
        child_read, write_fd = os.pipe()
        read_fd, child_write = os.pipe()
        args = [
            executable, "--headless=new", "--remote-debugging-pipe", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check", "--disable-gpu",
        ]
        # Chromium refuses to run as root otherwise, and CI runners may not let it make a
        # sandbox. The tests only open pages of their own server.
        if os.geteuid() == 0 or os.environ.get("CI"):
            args.append("--no-sandbox")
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
            if init_script:
                browser.call("Page.addScriptToEvaluateOnNewDocument", source=init_script)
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
