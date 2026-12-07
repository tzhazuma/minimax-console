#!/usr/bin/env python3
"""Background keeper for the MiniMax console SSH tunnel.

Runs the same :class:`tunnel_core.TunnelManager` as the console server but as
a logon-started daemon, so the forwards stay warm even when the console is
closed.  It listens on a loopback HTTP status port (default 13099) and doubles
as the single-instance guard: a second copy exits immediately because the
port is taken.

    python tunnel_daemon.py                 # serve status + keep warm
    python tunnel_daemon.py --ensure-once   # ensure, print JSON, exit
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tunnel_core


def _json(handler: BaseHTTPRequestHandler, payload: dict, status: int = 200) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=os.path.join(here, "config.json"))
    parser.add_argument("--status-port", type=int, default=0)
    parser.add_argument("--target", default="", help="只守护这一个目标（默认：全部）")
    parser.add_argument("--ensure-once", action="store_true")
    args = parser.parse_args()

    config = tunnel_core.load_config(args.config)
    targets = tunnel_core.target_list(config)
    if args.target:
        targets = [t for t in targets if t["id"] == args.target]
        if not targets:
            print(f"未知目标：{args.target}")
            return 2
    managers = {t["id"]: tunnel_core.TunnelManager(config, t) for t in targets}

    if args.ensure_once:
        results = {tid: {"ok": manager.ensure(), "status": manager.status()}
                   for tid, manager in managers.items()}
        print(json.dumps({"ok": all(item["ok"] for item in results.values()),
                          "targets": results}, ensure_ascii=False, indent=2))
        return 0 if all(item["ok"] for item in results.values()) else 1

    port = args.status_port or int(config["ssh"].get("daemon_status_port", 13099))

    def collect() -> dict:
        return {tid: manager.status() for tid, manager in managers.items()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):  # keep the log quiet
            pass

        def do_GET(self):  # noqa: N802
            if self.path.split("?")[0] in ("/", "/status", "/health"):
                tunnels = collect()
                _json(self, {
                    "daemon": True,
                    "pid": os.getpid(),
                    "uptime": round(time.time() - started_at, 1),
                    "active_target": config.get("active_target"),
                    "up": all(item.get("up") for item in tunnels.values()),
                    "targets": tunnels,
                    "tunnel": tunnels.get(config.get("active_target")) or next(
                        iter(tunnels.values()), {}),
                })
            else:
                _json(self, {"error": "not found"}, 404)

        def do_POST(self):  # noqa: N802
            path = self.path.split("?")[0]
            if path in ("/ensure", "/ensure_all"):
                results = {tid: {"ok": manager.ensure(), "tunnel": manager.status()}
                           for tid, manager in managers.items()}
                ok = all(item["ok"] for item in results.values())
                _json(self, {"ok": ok, "targets": results}, 200 if ok else 503)
            else:
                _json(self, {"error": "not found"}, 404)

    started_at = time.time()
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        print(f"another tunnel daemon already owns 127.0.0.1:{port} ({exc}); exiting")
        return 0

    for manager in managers.values():
        threading.Thread(target=manager.watchdog, daemon=True).start()
        threading.Thread(target=manager.ensure, daemon=True).start()

    tunnel_core.log(
        f"tunnel daemon pid={os.getpid()} status=http://127.0.0.1:{port}/status "
        f"targets={[(tid, m.remote, [f['local_port'] for f in m.forwards]) for tid, m in managers.items()]}"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for manager in managers.values():
            manager.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
