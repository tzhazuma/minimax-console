#!/usr/bin/env python3
"""On-demand SSH tunnel shared by the console server and the tunnel daemon.

The pattern is adapted from ``remote/qwen4_service/qwen4_autotunnel.py``:

* one ``ssh -N -L`` process carries all forwards for the three MiniMax
  services (remote 30010/30020/30030 -> local 13010/13020/13030);
* each lab host (148, 149) is a *target* with its own manager and its own
  local port offset (149 adds 100: 13110/13120/13130), so both tunnels can
  be up at the same time;
* the tunnel is opened lazily, the first request that needs it starts it;
* a watchdog re-opens it after a VPN drop or an SSH disconnect;
* every local port is checked with a TCP connect, so "tunnel up" is a fact
  about the local listening sockets, not a guess about the SSH process.

The console server imports :class:`TunnelManager` and calls ``ensure()``
before a generation request.  ``tunnel_daemon.py`` runs the same manager as a
logon-started background keeper.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time

# Git's OpenSSH build is preferred on this machine: the Windows OpenSSH build
# rejects keys whose ACLs it considers too open, while the MSYS build tolerates
# them.  Kept identical to the qwen4 autotunnel for the same reason.
GIT_SSH_CANDIDATES = [
    r"C:\Program Files\Git\usr\bin\ssh.exe",
    r"C:\Program Files\Git\bin\ssh.exe",
]


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        print(f"{stamp} {message}", flush=True)
    except (OSError, ValueError):
        pass


def load_config(path: str) -> dict:
    """Load config.json and resolve every path relative to the config file."""
    path = os.path.abspath(os.path.expanduser(path))
    with open(path, "r", encoding="utf-8") as handle:
        config = json.load(handle)
    base = os.path.dirname(path)

    def resolve(value: str) -> str:
        value = os.path.expanduser(value)
        return value if os.path.isabs(value) else os.path.abspath(os.path.join(base, value))

    config["_config_path"] = path
    config["_base_dir"] = base
    ssh = config.setdefault("ssh", {})
    ssh["log_dir"] = resolve(ssh.get("log_dir", "logs/tunnel"))
    ssh["key"] = os.path.expanduser(ssh.get("key", "~/.ssh/id_ed25519_kimi_5090"))
    server = config.setdefault("server", {})
    server.setdefault("output_dir", "output")
    server["output_dir"] = resolve(server["output_dir"])
    server["log_dir"] = resolve(server.get("log_dir", "logs"))
    return config


def public_config(config: dict) -> dict:
    """Config with the resolved internal keys stripped, safe to write back."""
    return {k: v for k, v in config.items() if not k.startswith("_")}


def port_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def pick_ssh(preferred: str) -> str:
    if preferred and os.path.exists(preferred):
        return preferred
    for candidate in GIT_SSH_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    return shutil.which("ssh") or "ssh"


def target_list(config: dict) -> list[dict]:
    """Every configured forward target, ``ssh`` alone counting as one."""
    targets = config.get("targets")
    if isinstance(targets, dict):
        targets = [{"id": key, **(value or {})} for key, value in targets.items()]
    if not isinstance(targets, list) or not targets:
        ssh = config.get("ssh", {})
        return [{
            "id": str(config.get("active_target") or "default"),
            "label": ssh.get("host", ""),
            "host": ssh.get("host", ""),
            "user": ssh.get("user", ""),
            "local_port_offset": 0,
        }]
    out = []
    for index, entry in enumerate(targets):
        entry = dict(entry)
        entry.setdefault("id", f"target{index + 1}")
        entry.setdefault("local_port_offset", 0)
        out.append(entry)
    return out


def find_target(config: dict, target_id: str | None) -> dict:
    targets = target_list(config)
    wanted = str(target_id or config.get("active_target") or "")
    for entry in targets:
        if entry["id"] == wanted:
            return entry
    return targets[0]


class TunnelManager:
    """One ssh process, several ``-L`` forwards, lazy start and watchdog.

    Each instance carries the forwards of exactly one *target* (a lab host).
    Targets offset their local ports (148 -> 13010/13020/13030, 149 ->
    13110/13120/13130) so two tunnels can run side by side without clashes.
    """

    def __init__(self, config: dict, target: dict | None = None) -> None:
        ssh = config.get("ssh", {})
        self.target = find_target(config, (target or {}).get("id")) if target else None
        if self.target is None:
            self.target = {
                "id": "default",
                "host": ssh.get("host", "10.19.138.148"),
                "user": ssh.get("user", "tangzh"),
                "local_port_offset": 0,
            }
        self.target_id = str(self.target.get("id", "default"))
        self.ssh_host = self.target.get("host") or ssh.get("host", "10.19.138.148")
        self.ssh_user = self.target.get("user") or ssh.get("user", "tangzh")
        self.remote = f"{self.ssh_user}@{self.ssh_host}"
        self.key = self.target.get("key") or ssh.get("key") or os.path.expanduser(
            "~/.ssh/id_ed25519_kimi_5090")
        self.ssh_bin = pick_ssh(str(ssh.get("ssh_bin") or ""))
        base_log = ssh.get("log_dir") or os.path.join(config["_base_dir"], "logs", "tunnel")
        self.log_dir = base_log if self.target_id in ("default", "") else os.path.join(
            base_log, self.target_id)
        self.connect_timeout = int(ssh.get("connect_timeout", 8))
        self.ensure_timeout = float(ssh.get("ensure_timeout", 25))
        self.watchdog_interval = float(ssh.get("watchdog_interval", 15))
        self.local_port_offset = int(self.target.get("local_port_offset") or 0)

        self.forwards: list[dict] = []
        for name, svc in config.get("services", {}).items():
            local = svc.get("local_port")
            remote = svc.get("remote_port")
            if local and remote:
                self.forwards.append({
                    "service": name,
                    "local_port": int(local) + self.local_port_offset,
                    "remote_port": int(remote),
                })
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._async_lock = threading.Lock()
        self._async_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._last_error = ""
        self._last_ensure = 0.0
        self.started_at = 0.0

    # -- observation -----------------------------------------------------
    def forward_up(self, local_port: int) -> bool:
        return port_open("127.0.0.1", local_port, timeout=1.2)

    def alive_all(self) -> bool:
        return bool(self.forwards) and all(
            self.forward_up(f["local_port"]) for f in self.forwards
        )

    def status(self) -> dict:
        proc = self._proc
        running = bool(proc is not None and proc.poll() is None)
        forwards = []
        for f in self.forwards:
            forwards.append({
                **f,
                "up": self.forward_up(f["local_port"]),
            })
        return {
            "target_id": self.target_id,
            "target_label": self.target.get("label") or self.target_id,
            "remote": self.remote,
            "ssh_bin": self.ssh_bin,
            "key": self.key,
            "process_running": running,
            "pid": proc.pid if running and proc is not None else None,
            "up": all(f["up"] for f in forwards) if forwards else False,
            "forwards": forwards,
            "last_error": self._last_error,
            "last_ensure": self._last_ensure,
            "started_at": self.started_at,
            "log_dir": self.log_dir,
        }

    def error_tail(self, limit: int = 1200) -> str:
        path = os.path.join(self.log_dir, "ssh.err.log")
        try:
            size = os.path.getsize(path)
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                if size > limit * 4:
                    handle.seek(-limit * 4, os.SEEK_END)
                return handle.read()[-limit:].strip()
        except OSError:
            return ""

    # -- lifecycle -------------------------------------------------------
    def start(self) -> bool:
        """Start ssh if any forward is missing. Returns True when up."""
        with self._lock:
            if self.alive_all():
                return True
            self._stop_existing()
            if not os.path.exists(self.key):
                self._last_error = f"SSH 私钥不存在：{self.key}"
                log(f"ERROR: {self._last_error}")
                return False
            os.makedirs(self.log_dir, exist_ok=True)
            args = [
                self.ssh_bin,
                "-N", "-T",
                "-i", self.key,
                "-o", "BatchMode=yes",
                "-o", "ExitOnForwardFailure=yes",
                "-o", f"ConnectTimeout={self.connect_timeout}",
                "-o", "ServerAliveInterval=20",
                "-o", "ServerAliveCountMax=3",
                "-o", "TCPKeepAlive=yes",
                "-o", "LogLevel=ERROR",
            ]
            for f in self.forwards:
                args += ["-L", f"127.0.0.1:{f['local_port']}:127.0.0.1:{f['remote_port']}"]
            args.append(self.remote)

            out = open(os.path.join(self.log_dir, "ssh.out.log"), "ab", buffering=0)
            err = open(os.path.join(self.log_dir, "ssh.err.log"), "ab", buffering=0)
            flags = 0
            if os.name == "nt":
                flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                    subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            try:
                self._proc = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                    creationflags=flags,
                    close_fds=True,
                )
            except OSError as exc:
                self._last_error = f"无法启动 ssh：{exc}"
                log(f"ERROR: {self._last_error}")
                return False
            finally:
                out.close()
                err.close()
            self.started_at = time.time()
            log(f"started ssh tunnel pid={self._proc.pid} target={self.target_id} "
                f"({len(self.forwards)} forwards -> {self.remote})")
            return True

    def _stop_existing(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def ensure(self, timeout: float | None = None) -> bool:
        """Make sure every forward is listening, starting ssh when needed."""
        if self.alive_all():
            self._last_error = ""
            return True
        if not self.forwards:
            self._last_error = "配置里没有可转发的服务端口"
            return False
        timeout = self.ensure_timeout if timeout is None else float(timeout)
        self._stop.clear()
        log(f"tunnel[{self.target_id}] is down, starting it")
        if not self.start():
            self._last_ensure = time.time()
            return False

        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._stop.is_set():
                return False
            if self.alive_all():
                self._last_error = ""
                self._last_ensure = time.time()
                log(f"tunnel[{self.target_id}] is up")
                return True
            proc = self._proc
            if proc is not None and proc.poll() is not None:
                tail = self.error_tail(600)
                self._last_error = (
                    f"ssh 进程退出（code {proc.returncode}）。"
                    + (f" 错误输出: {tail}" if tail else " 常见原因：VPN 掉线、主机不可达、密钥被拒。")
                )
                log(f"tunnel start failed: {self._last_error}")
                self._last_ensure = time.time()
                return False
            time.sleep(0.4)
        self._last_error = f"隧道在 {timeout:.0f} 秒内未建立"
        self._last_ensure = time.time()
        log(self._last_error)
        return False

    def ensure_async(self) -> None:
        """Kick an ensure attempt in the background, never blocking the GUI."""
        if self.alive_all():
            return
        with self._async_lock:
            if self._async_thread is not None and self._async_thread.is_alive():
                return
            self._async_thread = threading.Thread(target=self.ensure, daemon=True)
            self._async_thread.start()

    def watchdog(self, interval: float | None = None) -> None:
        interval = self.watchdog_interval if interval is None else float(interval)
        while not self._stop.is_set():
            self._stop.wait(interval)
            if self._stop.is_set():
                break
            if not self.alive_all():
                log(f"watchdog[{self.target_id}]: tunnel down, restarting")
                try:
                    self.ensure()
                except Exception as exc:  # noqa: BLE001
                    log(f"watchdog: restart failed: {exc}")

    def stop(self) -> None:
        self._stop.set()
        self._stop_existing()
