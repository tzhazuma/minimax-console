#!/usr/bin/env python3
"""End-to-end check of the local MiniMax console.

Run while ``start_console.ps1`` is up:

    .venv\\Scripts\\python.exe verify_console.py
    .venv\\Scripts\\python.exe verify_console.py --target 149 --kind image
    .venv\\Scripts\\python.exe verify_console.py --skip-generate

What it verifies, in order:

  1. the console answers ``/api/health``;
  2. ``/api/targets`` lists the configured lab hosts (148 / 149);
  3. ``/api/status`` shows the SSH forwards and every service;
  4. the on-demand loader router is readable per service: ``/api/status``
     (loaded / profile / idle timer) and ``/api/profiles`` (dynamic profile
     list), both proxied through the console;
  5. a minimal generation task per online service really runs and its
     artifact is downloadable.

A service that is offline is reported as SKIP, never as PASS.  A model that
has to be loaded on demand can take many minutes; when the wait limit is hit
the task is reported FAIL with the last observed phase, not as success.  Exit
code 0 means every attempted check passed.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
STATE_LABEL = {
    "online": "在线",
    "not_ready": "启动中/未就绪",
    "service_down": "服务未启动",
    "tunnel_down": "隧道未建立",
    "unreachable": "不可达",
}

MINIMAL_TASKS = {
    "music": {
        "kind": "music",
        "prompt": "A short calm piano melody for a verification test.",
        "duration": 10,
        "style": "calm piano",
    },
    "video": {
        "kind": "video",
        "prompt": "A red balloon floating in a clear blue sky, static camera.",
        "duration": 4,
        "aspect_ratio": "16:9",
    },
    "image": {
        "kind": "image",
        "prompt": "A red apple on a white table, studio photo.",
        "resolution": "1024x1024",
        "aspect_ratio": "1:1",
    },
}
EXPECTED_KIND = {"music": "audio", "video": "video", "image": "image"}

RESULTS: list[tuple[str, str, str]] = []


def record(status: str, name: str, detail: str) -> None:
    RESULTS.append((status, name, detail))
    print(f"  {status:<4} {name}: {detail}" if detail else f"  {status:<4} {name}")


def request_json(url: str, method: str = "GET", body: dict | None = None, timeout: float = 30.0):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with OPENER.open(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"detail": raw[:800]}
        return exc.code, payload


def wait_console(base: str, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, payload = request_json(f"{base}/api/health", timeout=3)
            if status == 200 and payload.get("ok"):
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    return False


def fmt_seconds(value) -> str:
    if value is None:
        return "?"
    value = float(value)
    if value >= 120:
        return f"{value / 60:.0f} 分钟"
    return f"{value:.0f}s"


def print_router(kind: str, service: dict) -> None:
    router = service.get("router") or {}
    if not router.get("available"):
        record("WARN", f"router/{kind}", f"路由器 /api/status 不可读：{router.get('error') or '无响应'}")
        return
    if router.get("loaded"):
        gpus = router.get("gpus") or []
        gpu_text = f"{len(gpus)} 卡" if gpus else ""
        free = router.get("gpu_free_mib")
        free_text = f"空闲 {free / 1024:.1f} GB" if free else ""
        detail = " ".join(part for part in [
            f"已加载 profile={router.get('profile') or router.get('default_profile')}",
            gpu_text, free_text,
        ] if part)
    else:
        detail = "未加载（不占显存，请求时按需拉起）"
        if router.get("idle_for_s") is not None:
            detail += f"，已空闲 {fmt_seconds(router.get('idle_for_s'))}"
        if router.get("idle_timeout_s"):
            detail += f"，闲置 {fmt_seconds(router.get('idle_timeout_s'))} 自动卸载"
    record("INFO", f"router/{kind}", detail)
    options = [item.get("value") for item in router.get("profile_options") or []]
    if options:
        record("INFO", f"profiles/{kind}", f"{len(options)} 个：{', '.join(options)}")


def print_status(status: dict) -> dict:
    target = status.get("target", {})
    record("INFO", "target", f"{target.get('id')} · {target.get('host')} · 端口偏移 +{target.get('offset')}")
    tunnel = status.get("tunnel", {})
    forwards = tunnel.get("forwards", [])
    mapped = ", ".join(
        f"{f['local_port']}→{f['remote_port']}({'up' if f['up'] else 'down'})"
        for f in forwards
    ) or "无"
    record("PASS" if tunnel.get("up") else "FAIL", "tunnel",
           f"{tunnel.get('remote')} · {mapped}")
    daemon_up = tunnel.get("daemon", {}).get("running")
    record("INFO", "tunnel daemon", "在线" if daemon_up else "未运行（控制台内按需拉起）")
    if tunnel.get("last_error"):
        record("WARN", "tunnel error", tunnel["last_error"])

    services = status.get("services", {})
    for name, svc in services.items():
        label = svc.get("label", name)
        state = STATE_LABEL.get(svc.get("state"), svc.get("state"))
        latency = svc.get("latency_ms")
        latency_text = f", {latency} ms" if latency is not None else ""
        note = f" — {svc['note']}" if svc.get("note") else ""
        record("PASS" if svc.get("state") == "online" else "SKIP", f"service/{name}",
               f"{label}: {state}{latency_text}{note} (127.0.0.1:{svc.get('local_port')})")
        print_router(name, svc)
    return services


def check_profiles(base: str, kind: str) -> list[str]:
    status, payload = request_json(f"{base}/api/services/{kind}/profiles", timeout=15)
    if status != 200:
        record("FAIL", f"api/profiles/{kind}", f"HTTP {status}: {payload.get('detail') or payload}")
        return []
    names = sorted((payload.get("profiles") or {}).keys())
    record("PASS" if names else "FAIL", f"api/profiles/{kind}",
           f"{len(names)} 个配置，默认 {payload.get('default')}：{', '.join(names)}")
    for name in names:
        meta = payload["profiles"][name] or {}
        vram = meta.get("estimated_vram_gb")
        desc = (meta.get("description") or "").replace("\n", " ")
        record("INFO", f"  {kind}/{name}",
               f"约 {vram} GB · {meta.get('gpu_count')} 卡 · {meta.get('quantization')} · "
               + (desc[:70] + ("…" if len(desc) > 70 else "")))
    return names


def check_artifact(base: str, task: dict) -> tuple[bool, str]:
    info = task.get("file") or {}
    if not info.get("url"):
        return False, "任务成功但没有产物 URL"
    request = urllib.request.Request(base + info["url"], method="GET")
    request.add_header("Range", "bytes=0-1023")
    try:
        with OPENER.open(request, timeout=30) as response:
            data = response.read(1024)
            ctype = response.headers.get("Content-Type", "")
            code = response.status
    except Exception as exc:  # noqa: BLE001
        return False, f"下载产物失败：{exc}"
    expected = EXPECTED_KIND.get(task.get("kind", ""), "")
    if not expected or not ctype.startswith(expected):
        return False, f"产物 Content-Type 为 {ctype!r}，期望 {expected}/*"
    if not data:
        return False, "产物为空"
    return True, f"HTTP {code}, {ctype}, 前 {len(data)} 字节可读, 总大小 {info.get('size')} B"


def run_task(base: str, kind: str, timeout: float, poll: float,
             profile: str | None) -> tuple[str, str]:
    body = dict(MINIMAL_TASKS[kind])
    if profile:
        body["load_profile"] = profile
    status, payload = request_json(f"{base}/api/generate", method="POST", body=body)
    if status not in (200, 202):
        return "FAIL", f"提交失败 HTTP {status}: {payload.get('detail') or payload}"
    task_id = payload["task_id"]
    sent = (payload.get("task") or {}).get("params", {})
    record("PASS", f"submit/{kind}",
           f"task_id={task_id}，load_profile={sent.get('load_profile') or '(路由器默认)'}")

    deadline = time.time() + timeout
    last_phase = None
    task = {}
    while time.time() < deadline:
        status, task = request_json(f"{base}/api/tasks/{task_id}")
        if status != 200:
            return "FAIL", f"查询任务失败 HTTP {status}: {task.get('detail')}"
        phase = f"{task.get('status')}/{task.get('phase')} {int((task.get('progress') or 0) * 100)}%"
        if phase != last_phase:
            print(f"       {phase}")
            last_phase = phase
        if task.get("status") in ("succeeded", "failed"):
            break
        time.sleep(poll)
    else:
        return "FAIL", (f"任务 {task_id} 在 {timeout:.0f}s 内未结束"
                        f"（最后状态 {task.get('status')}/{task.get('phase')}）。"
                        "按需加载的模型首次拉起可能要数分钟，请加大 --timeout 后重试。")

    if task.get("status") == "failed":
        return "FAIL", f"任务失败：{task.get('error')}"
    ok, detail = check_artifact(base, task)
    return ("PASS" if ok else "FAIL"), detail


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8765")
    parser.add_argument("--timeout", type=float, default=900.0, help="单个任务的等待上限（秒）")
    parser.add_argument("--poll", type=float, default=5.0)
    parser.add_argument("--kind", action="append", choices=sorted(MINIMAL_TASKS),
                        help="只验证这些服务（可重复）")
    parser.add_argument("--profile", default="", help="提交时使用的 load_profile（默认交给路由器）")
    parser.add_argument("--target", default="", help="先切换到该目标（148 / 149）再检查")
    parser.add_argument("--skip-generate", action="store_true", help="只检查状态，不提交任务")
    args = parser.parse_args()
    base = args.url.rstrip("/")

    print(f"控制台地址 : {base}")
    print()
    print("[1/5] 控制台健康检查")
    if not wait_console(base):
        record("FAIL", "api/health", "无法连接控制台，请先运行 start_console.ps1")
        print("\nRESULT     : FAIL")
        return 1
    _, health = request_json(f"{base}/api/health", timeout=5)
    record("PASS", "api/health", json.dumps(health, ensure_ascii=False))

    if args.target:
        print()
        print(f"[1.5/5] 切换到目标 {args.target}")
        status, payload = request_json(f"{base}/api/target", method="POST",
                                       body={"id": args.target}, timeout=30)
        if status == 200:
            record("PASS", "api/target", f"已切换到 {args.target}")
        else:
            record("FAIL", "api/target", f"HTTP {status}: {payload.get('detail')}")
            print("\nRESULT     : FAIL")
            return 1

    print()
    print("[2/5] 目标主机")
    try:
        status, targets = request_json(f"{base}/api/targets", timeout=10)
    except Exception as exc:  # noqa: BLE001
        status, targets = 0, {"detail": str(exc)}
    if status == 200 and targets.get("targets"):
        for target in targets["targets"]:
            ports = ", ".join(f"{k}:{v}" for k, v in (target.get("local_ports") or {}).items())
            record("PASS", f"target/{target['id']}",
                   f"{target.get('host')}{' [当前]' if target.get('active') else ''} · {ports}")
    else:
        record("FAIL", "api/targets", f"HTTP {status}: {targets.get('detail')}")

    print()
    print("[3/5] 隧道与服务状态")
    try:
        _, status_payload = request_json(f"{base}/api/status", timeout=40)
    except Exception as exc:  # noqa: BLE001
        record("FAIL", "api/status", str(exc))
        print("\nRESULT     : FAIL")
        return 1
    services = print_status(status_payload)

    print()
    print("[4/5] 按需加载路由器（/api/status、/api/profiles）")
    for kind in services:
        if services[kind].get("state") == "online":
            check_profiles(base, kind)

    results: dict[str, tuple[str, str]] = {}
    if not args.skip_generate:
        print()
        print("[5/5] 在线服务的最小生成任务")
        try:
            request_json(f"{base}/api/tunnel/ensure", method="POST", timeout=45)
        except Exception as exc:  # noqa: BLE001
            record("WARN", "tunnel/ensure", f"请求异常（继续检查状态）：{exc}")
        wanted = set(args.kind) if args.kind else set(services)
        online = [name for name, svc in services.items()
                  if svc.get("state") == "online" and name in wanted]
        if not online:
            record("SKIP", "generate", "没有可用的在线服务，跳过端到端生成验证")
        for kind in online:
            result, detail = run_task(base, kind, args.timeout, args.poll, args.profile or None)
            results[kind] = (result, detail)
            record(result, f"generate/{kind}", detail)
    else:
        print()
        print("[5/5] 生成任务（--skip-generate，已跳过）")

    print()
    print("汇总：")
    all_ok = True
    for status_kind, name, detail in RESULTS:
        if status_kind == "FAIL":
            all_ok = False
    for status_kind, name, detail in RESULTS:
        if status_kind in ("FAIL", "WARN", "SKIP") or name.startswith(("generate/", "service/", "tunnel")):
            print(f"  {status_kind:<4} {name}: {detail}")
    passed = sum(1 for item in RESULTS if item[0] == "PASS")
    print(f"\n  共 {len(RESULTS)} 项检查：{passed} 项 PASS，"
          f"{sum(1 for item in RESULTS if item[0] == 'FAIL')} 项 FAIL，"
          f"{sum(1 for item in RESULTS if item[0] == 'SKIP')} 项 SKIP")
    print("\nRESULT     :", "PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
