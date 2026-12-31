#!/usr/bin/env python3
"""Yolodesk: Lightweight AAP (Agent Approval Protocol) server and Web UI."""

from __future__ import annotations

import argparse
from http.server import ThreadingHTTPServer
from pathlib import Path
import signal
import threading
from typing import Any

from yolodesk_server.approvals import ApprovalHub
from yolodesk_server.reset import delete_all_data
from yolodesk_server.rules import BUNDLED_RULES_PATH, RuleStore
from yolodesk_server.usage import UsageCache, UsageHistory
from yolodesk_server.web import make_handler

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
# Not 0, as systemd restarts the service only on failure.
RESET_EXIT_CODE = 75
DEFAULT_RULES_PATH = Path.home() / ".config" / "yolodesk" / "rules.json"


def serve(host: str, port: int, rules_path: Path, *, internal_port: int = 0) -> None:
    hub = ApprovalHub(RuleStore(rules_path, BUNDLED_RULES_PATH), remote_review=True)
    usage = UsageCache(
        rules_path.with_name("agent-usage.json"),
        history=UsageHistory(rules_path.with_name("usage-history.sqlite3")),
    )
    hub.usage = usage
    usage.openrouter_budget = hub.openrouter.weekly_budget
    vm_manager = None
    try:
        from vm_manager import VMManager
        vm_manager = VMManager(rules_path.parent, internal_port=internal_port or 8788)
    except ImportError:
        vm_manager = None

    reset = threading.Event()

    def _request_reset() -> None:
        reset.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    handler = make_handler(hub, usage=usage, vm_manager=vm_manager, request_reset=_request_reset)

    class YolodeskServer(ThreadingHTTPServer):
        def service_actions(self) -> None:
            hub.expire_review_jobs()

    server = YolodeskServer((host, port), handler)
    server.guest_only = False
    internal_server = None
    if internal_port > 0:
        internal_server = YolodeskServer(("127.0.0.1", internal_port), handler)
        internal_server.guest_only = True
        threading.Thread(target=internal_server.serve_forever, name="guest-api", daemon=True).start()
        print(f"Yolodesk internal guest API on http://127.0.0.1:{internal_port}", flush=True)

    if vm_manager is not None:
        vm_manager.prefetch_base_image()
        vm_manager.autostart_vms()

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    print(f"Yolodesk listening on http://{host}:{port} (rules: {rules_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if internal_server is not None:
            internal_server.shutdown()
            internal_server.server_close()
        if vm_manager is not None:
            if reset.is_set():
                vm_manager.kill_all()
            else:
                vm_manager.shutdown_all()
        server.server_close()
    if reset.is_set():
        delete_all_data(rules_path)
        print("All data deleted; exiting for Docker or systemd to start Yolodesk again.", flush=True)
        raise SystemExit(RESET_EXIT_CODE)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Yolodesk: Lightweight AAP server and Web UI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run the Yolodesk server and Web UI")
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_serve.add_argument("--internal-port", type=int, default=0)
    p_serve.add_argument("--rules", type=Path, default=DEFAULT_RULES_PATH)

    args = parser.parse_args(argv)
    if args.cmd == "serve":
        serve(args.host, args.port, args.rules, internal_port=args.internal_port)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
