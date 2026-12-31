"""Reset all data: the API, stopping the VM, and a real server that starts empty the next time."""

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

from browser import wait_for
import vm_manager

ROOT = Path(__file__).resolve().parents[1]
# The server without a VM manager, which would download a base image.
SERVER = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
sys.modules["vm_manager"] = None
import yolodesk
yolodesk.main(sys.argv[1:])
"""


class ResetServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def start_server(self) -> subprocess.Popen:
        server = subprocess.Popen(
            [sys.executable, "-c", SERVER, "serve", "--port", str(self.port),
             "--rules", str(self.data / "rules.json")], stdout=subprocess.DEVNULL)
        self.addCleanup(server.wait, 10)
        self.addCleanup(server.terminate)
        return server

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        with urllib.request.urlopen(urllib.request.Request(
            self.url + path, method=method, data=None if payload is None else json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        ), timeout=5) as response:
            return json.load(response)

    def state(self) -> dict | None:
        try:
            return self.request("GET", "/api/ui/state")
        except OSError:  # not listening yet, or being reset
            return None

    def test_reset_deletes_the_data_and_exits_for_a_restart(self) -> None:
        server = self.start_server()
        wait_for(self.state, timeout=15, what="the server")
        self.request("POST", "/api/ui/projects", {"name": "Old", "repos": [], "color": 1})
        kept = {"images/base.qcow2", "someone-elses.txt"}
        for name in (*kept, "vms/default/data.qcow2", "vms/default/secrets/auth-vault.json", "openrouter.json",
                     "message-files/2026-01-01/0a1b2c3d4e.png",
                     "history.jsonl", "queue.json", "rule-hits.json"):
            path = self.data / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[]")

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(urllib.request.Request(
                self.url + "/api/ui/reset-all", data=b"{}", headers={"Content-Type": "text/plain"}), timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        self.request("POST", "/api/ui/reset-all", {})
        # Not 0, or systemd would leave it stopped (Restart=on-failure).
        self.assertEqual(server.wait(15), 75)
        left = {str(p.relative_to(self.data)) for p in self.data.rglob("*") if p.is_file()}
        self.assertEqual(left, kept)
        self.start_server()
        state = wait_for(self.state, timeout=15, what="the restarted server")
        self.assertEqual(state["projects"], [])


class KillVmTest(unittest.TestCase):
    def test_kill_stops_qemu_without_a_shutdown_in_the_guest(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        vm = vm_manager.ManagedVM("default", data_dir=base / "data", runtime_dir=base / "run",
                                  guest_agent_dir=base / "agent", internal_port=0)
        started = threading.Event()

        def run() -> None:
            # QEMU may start only after the kill was asked for.
            started.wait(10)
            vm._proc = subprocess.Popen(["sleep", "60"])
            vm._proc.wait()

        vm._worker = threading.Thread(target=run, daemon=True)
        vm._worker.start()
        threading.Timer(0.3, started.set).start()
        with mock.patch.object(vm, "backup_agent_credentials") as backup:
            vm.kill()
        self.assertFalse(vm._worker.is_alive())
        self.assertIsNotNone(vm._proc.poll())
        backup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
