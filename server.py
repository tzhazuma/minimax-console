#!/usr/bin/env python3
"""Local MiniMax console: FastAPI app + async generation tasks.

Everything runs on the laptop.  Generation requests go to 127.0.0.1:130x0
(the local ends of an SSH tunnel), never directly to 10.19.138.148, so large
request bodies and long streaming responses are not affected by the Windows
direct-connect problems described in the qwen4 deployment notes.

Remote endpoints are configurable (see config.json).  When a remote service is
offline the console still starts, the status panel reports the reason, and a
submission fails with an explicit error instead of fabricating a result.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import math
import mimetypes
import os
import re
import socket
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import tunnel_core

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("MINIMAX_CONSOLE_CONFIG", str(BASE_DIR / "config.json"))).expanduser().resolve()
CONFIG = tunnel_core.load_config(str(CONFIG_PATH))
with open(CONFIG_PATH, "r", encoding="utf-8") as _handle:
    RAW_CONFIG = json.load(_handle)

OUTPUT_DIR = Path(CONFIG["server"]["output_dir"])
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
Path(CONFIG["server"]["log_dir"]).mkdir(parents=True, exist_ok=True)

TUNNEL_LOCK = threading.RLock()
TUNNELS: dict[str, tunnel_core.TunnelManager] = {}
EXECUTOR = ThreadPoolExecutor(max_workers=int(CONFIG["server"].get("max_parallel", 3)))
CONFIG_LOCK = threading.RLock()
STATUS_LOCK = threading.Lock()
STATUS_CACHE: dict[str, Any] = {"at": 0.0, "payload": None}

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
MEDIA_CATEGORIES = {"audio", "video", "image"}
MAX_INLINE_IMAGE_BYTES = 16 * 1024 * 1024

DATA_URI_RE = re.compile(r"data:(audio|video|image)/[A-Za-z0-9.+\-]+;base64,[A-Za-z0-9+/=\r\n]+")
URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")
BASE64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")

MIME_EXT = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-msvideo": ".avi",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "application/pdf": ".pdf",
}

EXT_MIME = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
}


class GenError(Exception):
    """A user-facing generation failure."""


def log(message: str) -> None:
    tunnel_core.log(message)


def now() -> float:
    return time.time()


# --------------------------------------------------------------------------
# config helpers
# --------------------------------------------------------------------------
def effective_base(service: dict) -> str:
    base = (service.get("base_url") or "").strip()
    if base:
        return base.rstrip("/")
    return f"http://127.0.0.1:{int(service['local_port'])}"


def all_targets() -> list[dict]:
    with CONFIG_LOCK:
        return [dict(t) for t in tunnel_core.target_list(CONFIG)]


def target_by_id(target_id: str | None) -> dict:
    with CONFIG_LOCK:
        return dict(tunnel_core.find_target(CONFIG, target_id))


def active_target_id() -> str:
    return target_by_id(None)["id"]


def resolved_services(target_id: str | None = None) -> dict[str, dict]:
    """Services as seen from one target: local ports shifted by its offset."""
    target = target_by_id(target_id)
    offset = int(target.get("local_port_offset") or 0)
    with CONFIG_LOCK:
        items = {name: dict(svc) for name, svc in CONFIG.get("services", {}).items()}
    out: dict[str, dict] = {}
    for name, svc in items.items():
        base_local = svc.get("local_port")
        if base_local:
            svc["base_local_port"] = int(base_local)
            svc["local_port"] = int(base_local) + offset
        svc["target_id"] = target["id"]
        svc["target_label"] = target.get("label") or target["id"]
        out[name] = svc
    return out


def service_for(kind: str, target_id: str | None = None) -> dict:
    service = resolved_services(target_id).get(kind)
    if not service:
        raise HTTPException(status_code=404, detail=f"未知服务类型：{kind}")
    return service


def tunnel_for(target_id: str | None = None) -> tunnel_core.TunnelManager:
    target = target_by_id(target_id)
    tid = target["id"]
    with TUNNEL_LOCK:
        manager = TUNNELS.get(tid)
        if manager is None:
            manager = tunnel_core.TunnelManager(CONFIG, target)
            TUNNELS[tid] = manager
        return manager


def active_tunnel() -> tunnel_core.TunnelManager:
    return tunnel_for(None)


def write_config() -> None:
    with CONFIG_LOCK:
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(RAW_CONFIG, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp, CONFIG_PATH)


def normalize_paths(service: dict) -> list[str]:
    paths = service.get("generate_paths")
    if not paths and service.get("generate_path"):
        paths = [service["generate_path"]]
    if isinstance(paths, str):
        paths = [paths]
    return [p for p in (paths or []) if isinstance(p, str) and p.strip()]


# --------------------------------------------------------------------------
# task store
# --------------------------------------------------------------------------
class TaskStore:
    def __init__(self, path: Path, max_tasks: int = 300) -> None:
        self.path = path
        self.max_tasks = max_tasks
        self._lock = threading.RLock()
        self.tasks: dict[str, dict] = {}
        self.order: list[str] = []
        self.private_params: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                items = json.load(handle)
        except (OSError, ValueError) as exc:
            log(f"WARN: could not read task history {self.path}: {exc}")
            return
        for task in items if isinstance(items, list) else []:
            if not isinstance(task, dict) or not task.get("id"):
                continue
            if task.get("status") in ("queued", "running"):
                task["status"] = "failed"
                task["error"] = "控制台重启，任务被中断"
                task["finished_at"] = now()
                task["progress"] = 0.0
            self.tasks[task["id"]] = task
            self.order.append(task["id"])
        log(f"loaded {len(self.order)} tasks from {self.path}")

    def _persist_locked(self) -> None:
        items = [self.tasks[tid] for tid in self.order[: self.max_tasks]]
        tmp = self.path.with_suffix(".json.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(items, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as exc:
            log(f"WARN: could not persist task history: {exc}")

    def create(self, kind: str, public_params: dict, full_params: dict, est_seconds: float,
               target_id: str | None = None) -> dict:
        task = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "target_id": target_id,
            "status": "queued",
            "phase": "排队中",
            "progress": 0.02,
            "created_at": now(),
            "phase_started": now(),
            "started_at": None,
            "finished_at": None,
            "est_seconds": est_seconds,
            "params": public_params,
            "error": None,
            "raw_excerpt": None,
            "remote_http_status": None,
            "file": None,
        }
        with self._lock:
            self.tasks[task["id"]] = task
            self.order.insert(0, task["id"])
            self.private_params[task["id"]] = full_params
            while len(self.order) > self.max_tasks:
                old = self.order.pop()
                self.tasks.pop(old, None)
                self.private_params.pop(old, None)
            self._persist_locked()
        return task

    def update(self, task_id: str, **fields: Any) -> dict:
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            task.update(fields)
            task["updated_at"] = now()
            self._persist_locked()
            return task

    def get(self, task_id: str) -> dict | None:
        with self._lock:
            task = self.tasks.get(task_id)
            return dict(task) if task else None

    def get_private(self, task_id: str) -> dict | None:
        with self._lock:
            return dict(self.private_params.get(task_id) or {}) or None

    def list(self, limit: int = 100, kind: str | None = None) -> list[dict]:
        with self._lock:
            ids = self.order[:limit] if not kind else [
                tid for tid in self.order if self.tasks[tid].get("kind") == kind
            ][:limit]
            return [public_task(self.tasks[tid]) for tid in ids]


STORE = TaskStore(OUTPUT_DIR / "tasks.json")


def public_task(task: dict) -> dict:
    item = {k: v for k, v in task.items() if not k.startswith("_")}
    if item.get("status") == "running" and str(item.get("phase") or "").startswith("生成中"):
        est = float(item.get("est_seconds") or 60)
        started = item.get("phase_started") or item.get("started_at") or now()
        elapsed = max(0.0, now() - started)
        item["progress"] = round(min(0.92, 0.3 + 0.6 * elapsed / max(est, 1.0)), 3)
    if item.get("started_at"):
        end = item.get("finished_at") or now()
        item["elapsed"] = round(max(0.0, end - item["started_at"]), 1)
    return item


# --------------------------------------------------------------------------
# payload building
# --------------------------------------------------------------------------
DROPPED = object()
PLACEHOLDER_RE = re.compile(r"^\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$")
INLINE_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def substitute(node: Any, variables: dict) -> Any:
    if isinstance(node, dict):
        result = {}
        for key, value in node.items():
            resolved = substitute(value, variables)
            if resolved is not DROPPED:
                result[key] = resolved
        return result
    if isinstance(node, list):
        result = []
        for value in node:
            resolved = substitute(value, variables)
            if resolved is not DROPPED:
                result.append(resolved)
        return result
    if isinstance(node, str):
        match = PLACEHOLDER_RE.match(node)
        if match:
            key = match.group(1)
            return variables[key] if key in variables else DROPPED

        def replace(match: re.Match) -> str:
            key = match.group(1)
            value = variables.get(key)
            return "" if value is None else str(value)

        return INLINE_PLACEHOLDER_RE.sub(replace, node)
    return node


def image_part(data_uri: str | None) -> dict | None:
    if not data_uri:
        return None
    return {"type": "image_url", "image_url": {"url": data_uri}}


def data_uri_base64(data_uri: str | None) -> str:
    if not data_uri or "," not in data_uri:
        return ""
    return data_uri.split(",", 1)[1]


VIDEO_RESOLUTION_LONG_SIDE = {"768p": 768, "640p": 640, "512p": 512}
VIDEO_PIXEL_BUDGET = 768 * 448


def _align64(value: float) -> int:
    return max(128, int(math.floor(value / 64.0 + 0.5)) * 64)


def video_dims(ratio: str, resolution: str) -> tuple[int, int]:
    """Map an aspect ratio + resolution preset to a 64-aligned pixel size.

    The preset picks the long side (768/640/512); the ratio picks the shape.
    Sizes are snapped to multiples of 64 so they land on the usual video
    buckets (768x448, 640x384, 512x320 ...), and the total pixel count is
    capped so that a square-ish request does not blow up VRAM.
    """
    long_side = VIDEO_RESOLUTION_LONG_SIDE.get(resolution, 768)
    try:
        rw, rh = ratio.lower().split(":")
        aspect = float(rw) / float(rh)
    except (ValueError, ZeroDivisionError):
        aspect = 16.0 / 9.0
    if aspect <= 0:
        aspect = 16.0 / 9.0
    if aspect >= 1:
        width, height = long_side, long_side / aspect
    else:
        width, height = long_side * aspect, long_side
    width, height = _align64(width), _align64(height)
    if width * height > VIDEO_PIXEL_BUDGET:
        shrink = math.sqrt(VIDEO_PIXEL_BUDGET / (width * height))
        width, height = _align64(width * shrink), _align64(height * shrink)
    return width, height


def parse_size(size: str) -> tuple[int, int]:
    match = re.match(r"^\s*(\d{2,5})\s*[x×]\s*(\d{2,5})\s*$", size or "")
    if not match:
        return 1024, 1024
    return int(match.group(1)), int(match.group(2))


def build_variables(kind: str, params: dict) -> dict:
    prompt = (params.get("prompt") or "").strip()
    negative = (params.get("negative_prompt") or "").strip()
    variables: dict[str, Any] = {
        "prompt": prompt,
        "negative_prompt": negative,
    }
    if kind == "music":
        style = (params.get("style") or "").strip()
        lyrics = (params.get("lyrics") or "").strip()
        duration = int(params.get("duration") or 30)
        variables["style"] = style
        variables["style_suffix"] = f"\n风格/情绪提示：{style}" if style else ""
        variables["instructions"] = f"{prompt}, {style}" if style else prompt
        variables["lyrics"] = lyrics or "[instrumental]"
        variables["input"] = variables["lyrics"]
        variables["duration"] = duration
        variables["audio_duration"] = duration
    elif kind == "video":
        ratio = params.get("aspect_ratio") or "16:9"
        resolution = params.get("resolution") or "768p"
        width, height = video_dims(ratio, resolution)
        fps = int(params.get("fps") or 24)
        fps = max(8, min(60, fps))
        variables.update({
            "duration": int(params.get("duration") or 6),
            "aspect_ratio": ratio,
            "resolution": resolution,
            "width": width,
            "height": height,
            "fps": fps,
            "first_frame_part": image_part(params.get("first_frame")),
            "last_frame_part": image_part(params.get("last_frame")),
            "first_frame_data_uri": params.get("first_frame") or "",
            "last_frame_data_uri": params.get("last_frame") or "",
            "first_frame_base64": data_uri_base64(params.get("first_frame")),
            "last_frame_base64": data_uri_base64(params.get("last_frame")),
        })
    else:
        size = params.get("resolution") or "1024x1024"
        width, height = parse_size(size)
        variables.update({
            "size": size,
            "width": width,
            "height": height,
            "aspect_ratio": params.get("aspect_ratio") or "1:1",
            "image_part": image_part(params.get("reference_image")),
            "image_data_uri": params.get("reference_image") or "",
            "image_base64": data_uri_base64(params.get("reference_image")),
        })
    return variables


def build_payload(kind: str, service: dict, params: dict) -> dict:
    template = copy.deepcopy(service.get("payload_template") or {})
    if not template:
        raise GenError("该服务的 payload_template 为空，请在高级设置里配置请求模板")
    # A reference image is only forwarded when the backend really implements
    # the matching endpoint; otherwise the upload would be silently dropped.
    if params.get("reference_image") and not service.get("supports_reference_image", False):
        raise GenError("当前后端只实现了 /v1/images/generations，参考图编辑（/v1/images/edits）暂不可用")
    payload = substitute(template, build_variables(kind, params))
    profile = (params.get("load_profile") or "").strip()
    if profile:
        payload["load_profile"] = profile
    return payload


# --------------------------------------------------------------------------
# HTTP / result decoding
# --------------------------------------------------------------------------
def http_post_json(url: str, payload: dict, timeout: float, headers: dict | None = None) -> tuple[int, str, bytes, dict]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("User-Agent", "minimax-local-console/1.0")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with OPENER.open(request, timeout=timeout) as response:
            return response.status, response.headers.get("Content-Type", ""), response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read(), dict(exc.headers or {})


def http_get(url: str, timeout: float, headers: dict | None = None, read_limit: int | None = None) -> tuple[int, str, bytes, dict]:
    request = urllib.request.Request(url, method="GET")
    request.add_header("User-Agent", "minimax-local-console/1.0")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with OPENER.open(request, timeout=timeout) as response:
            data = response.read(read_limit) if read_limit else response.read()
            return response.status, response.headers.get("Content-Type", ""), data, dict(response.headers)
    except urllib.error.HTTPError as exc:
        body = exc.read(read_limit) if read_limit else exc.read()
        return exc.code, exc.headers.get("Content-Type", ""), body, dict(exc.headers or {})


def sniff_mime(data: bytes) -> str | None:
    if not data:
        return None
    head = data[:64]
    if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "video/x-msvideo"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"OggS":
        return "audio/ogg"
    if head[:4] == b"fLaC":
        return "audio/flac"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "video/webm"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand in (b"heic", b"heix", b"mif1"):
            return "image/heic"
        if brand in (b"M4A ", b"M4B "):
            return "audio/mp4"
        return "video/mp4"
    if head[:4] == b"%PDF":
        return "application/pdf"
    return None


def media_category(mime: str | None) -> str | None:
    if not mime:
        return None
    base = mime.split(";", 1)[0].strip().lower()
    if base in MIME_EXT:
        return base.split("/", 1)[0]
    category = base.split("/", 1)[0]
    return category if category in MEDIA_CATEGORIES else None


def guess_kind_from_url(url: str) -> str | None:
    path = urllib.parse.urlparse(url).path.lower()
    ext = os.path.splitext(path)[1]
    mime = EXT_MIME.get(ext)
    return media_category(mime) if mime else None


def collect_candidates(obj: Any, found: list[dict], depth: int = 0, key_hint: str = "") -> None:
    if depth > 16 or len(found) >= 80:
        return
    if isinstance(obj, str):
        text = obj.strip()
        if not text:
            return
        if text.startswith("data:") and ";base64," in text[:160]:
            match = re.match(r"data:([^;]+);base64,", text)
            found.append({"type": "data_uri", "value": text, "mime": match.group(1) if match else None})
            return
        for match in DATA_URI_RE.finditer(text):
            found.append({"type": "data_uri", "value": match.group(0), "mime": match.group(0)[5:].split(";", 1)[0]})
        for match in URL_RE.finditer(text):
            url = match.group(0).rstrip(".,);'\"")
            found.append({"type": "url", "value": url, "mime": None})
        if re.search(r"(b64|base64|data|image|audio|video|result|output|content|media)", key_hint, re.I):
            compact = re.sub(r"\s+", "", text)
            if len(compact) > 200 and BASE64_RE.match(compact) and len(compact) % 4 == 0:
                found.append({"type": "b64", "value": compact, "mime": None})
        return
    if isinstance(obj, dict):
        preferred = ["b64_json", "b64", "base64", "audio", "video", "image", "images", "audios", "videos",
                     "url", "audio_url", "video_url", "image_url", "uri", "file", "files", "output",
                     "outputs", "result", "results", "data", "content", "choices", "message", "artifact",
                     "artifacts", "media"]
        for key in preferred:
            if key in obj:
                collect_candidates(obj[key], found, depth + 1, key)
        for key, value in obj.items():
            if key not in preferred:
                collect_candidates(value, found, depth + 1, key)
        return
    if isinstance(obj, list):
        for item in obj[:8]:
            collect_candidates(item, found, depth + 1, key_hint)


def pick_candidate(candidates: list[dict], expected: str) -> dict | None:
    def guess(candidate: dict) -> str | None:
        if candidate.get("mime"):
            return media_category(candidate["mime"])
        if candidate["type"] == "url":
            return guess_kind_from_url(candidate["value"])
        return None

    for candidate in candidates:
        if guess(candidate) == expected:
            return candidate
    for candidate in candidates:
        if guess(candidate) is None:
            return candidate
    return None


def rewrite_remote_url(url: str, service: dict) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    ssh_host = CONFIG["ssh"].get("host", "").lower()
    if host == ssh_host:
        port_map = {}
        for svc in CONFIG.get("services", {}).values():
            if svc.get("remote_port") and svc.get("local_port"):
                port_map[int(svc["remote_port"])] = int(svc["local_port"])
        if parsed.port in port_map:
            netloc = f"127.0.0.1:{port_map[parsed.port]}"
            return urllib.parse.urlunparse(parsed._replace(netloc=netloc))
    return url


def normalize_loopback_port(url: str, base_url: str) -> str:
    """Backends may answer with 127.0.0.1:<internal port>; route that via our tunnel."""
    parsed = urllib.parse.urlparse(url)
    base = urllib.parse.urlparse(base_url)
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1") and parsed.port != base.port:
        return urllib.parse.urlunparse(parsed._replace(scheme=base.scheme, netloc=base.netloc))
    return url


def download_artifact(candidate: dict, service: dict, base_url: str) -> tuple[bytes, str | None]:
    ctype = candidate.get("mime")
    if candidate["type"] == "data_uri":
        try:
            header, data = candidate["value"].split(",", 1)
            return base64.b64decode(re.sub(r"\s+", "", data)), header.split(";", 1)[0].split(":", 1)[1]
        except (ValueError, IndexError) as exc:
            raise GenError(f"响应中的 data URI 无法解码：{exc}") from exc

    if candidate["type"] == "b64":
        raw = re.sub(r"\s+", "", candidate["value"])
        raw += "=" * (-len(raw) % 4)
        try:
            return base64.b64decode(raw), None
        except ValueError as exc:
            raise GenError(f"响应中的 base64 无法解码：{exc}") from exc

    url = candidate["value"]
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = base_url + url
    url = rewrite_remote_url(url, service)
    url = normalize_loopback_port(url, base_url)
    headers = {}
    if service.get("api_key"):
        headers["Authorization"] = f"Bearer {service['api_key']}"
    timeout = float(service.get("timeout") or 900)
    try:
        status, get_ctype, data, _ = http_get(url, timeout=timeout, headers=headers)
    except (urllib.error.URLError, socket.timeout, OSError) as exc:
        raise GenError(f"下载产物失败（{url}）：{exc}。若 URL 指向 10.19.138.148，请确认 VPN 与端口映射。") from exc
    if status >= 400:
        raise GenError(f"下载产物失败：HTTP {status}（{url}）")
    return data, get_ctype


def save_artifact(task_id: str, data: bytes, hinted_mime: str | None, expected_kind: str) -> dict:
    if not data:
        raise GenError("服务返回了空产物（0 字节）")
    mime = sniff_mime(data) or (hinted_mime or "").split(";", 1)[0].strip() or None
    category = media_category(mime)
    if category and category != expected_kind:
        raise GenError(f"产物类型不符：期望 {expected_kind}，实际 {mime}")
    if not mime or mime not in MIME_EXT:
        mime = mime or f"{expected_kind}/unknown"
    ext = MIME_EXT.get(mime, ".bin")
    name = f"{task_id}{ext}"
    path = OUTPUT_DIR / name
    path.write_bytes(data)
    return {"name": name, "mime": mime, "size": len(data), "url": f"/api/tasks/{task_id}/file"}


def extract_excerpt(body: bytes, ctype: str) -> str:
    try:
        text = body.decode("utf-8", errors="replace")
    except Exception:
        return ""
    text = re.sub(r"data:[^,]+,", "data:...,", text)
    return text[:1200]


def decode_response(body: bytes, ctype: str, service: dict, kind: str, base_url: str) -> tuple[bytes, str | None]:
    response_type = service.get("response_type", "auto")
    ctype_l = (ctype or "").lower()
    if response_type == "binary":
        return body, ctype
    if response_type == "auto" and media_category(ctype_l) and "json" not in ctype_l:
        return body, ctype

    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError as exc:
        if response_type == "json":
            raise GenError(f"服务返回的不是 JSON：{extract_excerpt(body, ctype)}") from exc
        return body, ctype

    candidates: list[dict] = []
    collect_candidates(payload, candidates)
    candidate = pick_candidate(candidates, kind)
    if candidate is None:
        raise GenError(
            "响应中没有找到可用的 " + kind + " 产物。响应片段："
            + extract_excerpt(body, ctype)
        )
    data, hinted = download_artifact(candidate, service, base_url)
    return data, hinted or candidate.get("mime")


# --------------------------------------------------------------------------
# generation worker
# --------------------------------------------------------------------------
def require_param(kind: str, params: dict) -> None:
    if not (params.get("prompt") or "").strip():
        raise HTTPException(status_code=400, detail="提示词不能为空")
    if kind == "video":
        duration = float(params.get("duration") or 6)
        if not 4 <= duration <= 15:
            raise HTTPException(status_code=400, detail="视频时长必须在 4–15 秒之间")
    if kind == "music" and len(str(params.get("lyrics") or "")) > 4000:
        raise HTTPException(status_code=400, detail="歌词过长（上限 4000 字符）")
    if kind == "music":
        duration = float(params.get("duration") or 30)
        if not 3 <= duration <= 600:
            raise HTTPException(status_code=400, detail="音乐时长必须在 3–600 秒之间")
    for field in ("reference_image", "first_frame", "last_frame"):
        value = params.get(field)
        if value and not str(value).startswith("data:image/"):
            raise HTTPException(status_code=400, detail=f"{field} 必须是 data:image/... 形式的图片")
        if value and len(value) > MAX_INLINE_IMAGE_BYTES * 1.4:
            raise HTTPException(status_code=400, detail=f"{field} 图片过大（上限约 16 MB）")


def public_params(kind: str, params: dict) -> dict:
    public = {
        key: value for key, value in params.items()
        if key not in ("reference_image", "first_frame", "last_frame")
    }
    if kind == "image":
        public["has_reference_image"] = bool(params.get("reference_image"))
    if kind == "video":
        public["has_first_frame"] = bool(params.get("first_frame"))
        public["has_last_frame"] = bool(params.get("last_frame"))
    return public


def generate_worker(task_id: str) -> None:
    task = STORE.get(task_id)
    if task is None:
        return
    kind = task["kind"]
    target_id = task.get("target_id") or active_target_id()
    service = service_for(kind, target_id)
    tunnel = tunnel_for(target_id)
    params = STORE.get_private(task_id) or {}
    paths = normalize_paths(service)
    base_url = effective_base(service)
    started = now()
    try:
        STORE.update(task_id, status="running", started_at=started, phase="准备隧道",
                     phase_started=now(), progress=0.08)
        if not (service.get("base_url") or "").strip():
            if not tunnel.ensure(timeout=float(CONFIG["ssh"].get("ensure_timeout", 25))):
                raise GenError(
                    "SSH 隧道无法建立：" + (tunnel.status().get("last_error") or "未知错误")
                    + f"。请确认深信服 aTrust VPN 已连接、{service.get('target_id')} 目标可达、SSH 私钥有效。"
                )
        if not paths:
            raise GenError("该服务没有配置生成路径（generate_paths）")

        payload = build_payload(kind, service, params)
        headers = {}
        if service.get("api_key"):
            headers["Authorization"] = f"Bearer {service['api_key']}"
        timeout = float(service.get("timeout") or 900)
        profile = payload.get("load_profile")
        phase = f"生成中（按需加载 {profile}）" if profile else "生成中"
        STORE.update(task_id, phase=phase, phase_started=now(), progress=0.3)

        response = None
        attempts = []
        for index, path in enumerate(paths):
            url = base_url + path
            try:
                status, ctype, body, _ = http_post_json(url, payload, timeout, headers)
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
                reason = str(getattr(exc, "reason", exc)).rstrip("。")
                lower = reason.lower()
                if "10054" in reason or "10061" in reason or "refused" in lower or "reset" in lower:
                    hint = "隧道端口已通，但远程服务没有正常响应（连接被重置/拒绝，通常表示服务尚未启动）。"
                elif "timed out" in lower or "timeout" in lower:
                    hint = "请求超时：请检查 VPN 是否在线，或在上方高级设置中延长超时。"
                else:
                    hint = "请检查 VPN、SSH 隧道与远程服务状态。"
                raise GenError(f"请求 {url} 失败：{reason}。{hint}") from exc
            attempts.append(f"{path} -> HTTP {status}")
            if status in (404, 405) and index + 1 < len(paths):
                log(f"task {task_id}: {path} returned {status}, trying next endpoint")
                STORE.update(task_id, phase="生成中", phase_started=now(), progress=0.3)
                continue
            if status >= 400:
                raise GenError(
                    f"服务返回 HTTP {status}（{url}）。响应片段："
                    + extract_excerpt(body, ctype)
                )
            response = (url, status, ctype, body)
            break
        if response is None:
            raise GenError("所有候选生成端点均不可用：" + "；".join(attempts))

        url, status, ctype, body = response
        STORE.update(task_id, remote_http_status=status, phase="下载产物",
                     phase_started=now(), progress=0.88)
        data, hinted = decode_response(body, ctype, service, service.get("kind", kind), base_url)
        expected = service.get("kind", kind)
        info = save_artifact(task_id, data, hinted, expected)
        STORE.update(task_id, status="succeeded", phase="完成", progress=1.0,
                     finished_at=now(), file=info, error=None)
        log(f"task {task_id} succeeded: {info['name']} ({info['mime']}, {info['size']} bytes)")
    except GenError as exc:
        log(f"task {task_id} failed: {exc}")
        STORE.update(task_id, status="failed", phase="失败", finished_at=now(),
                     error=str(exc), progress=0.0)
    except Exception as exc:  # noqa: BLE001
        log(f"task {task_id} crashed: {exc}\n{traceback.format_exc()}")
        STORE.update(task_id, status="failed", phase="失败", finished_at=now(),
                     error=f"内部错误：{exc}", progress=0.0)


# --------------------------------------------------------------------------
# status probing
# --------------------------------------------------------------------------
def query_daemon(port: int) -> dict:
    try:
        status, _, body, _ = http_get(f"http://127.0.0.1:{port}/status", timeout=0.6, read_limit=65536)
        if status == 200:
            payload = json.loads(body.decode("utf-8"))
            return {"running": True, "pid": payload.get("pid"), "uptime": payload.get("uptime")}
    except Exception:  # noqa: BLE001
        pass
    return {"running": False}


def probe_router(base: str, timeout: float = 4.0) -> dict:
    """Read the on-demand loader router's view: loaded? which profile? which GPUs?"""
    started = time.time()
    try:
        status, ctype, body, _ = http_get(base + "/api/status", timeout=timeout, read_limit=1 << 20)
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        return {"available": False, "error": str(getattr(exc, "reason", exc))}
    if status != 200:
        return {"available": False, "http_status": status, "error": extract_excerpt(body, ctype)}
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return {"available": False, "http_status": status, "error": "路由器 /api/status 返回非 JSON"}
    profiles = payload.get("profiles") or {}
    default_profile = payload.get("default_profile") or ""
    options = []
    for name, meta in profiles.items():
        meta = meta or {}
        vram = meta.get("estimated_vram_gb")
        label = name
        if vram:
            label += f" · 约 {vram} GB"
        if name == default_profile:
            label += " · 默认"
        options.append({
            "value": name,
            "label": label,
            "description": meta.get("description") or "",
            "estimated_vram_gb": vram,
            "gpu_count": meta.get("gpu_count"),
            "quantization": meta.get("quantization"),
            "ulysses_degree": meta.get("ulysses_degree"),
        })
    order = {name: index for index, name in enumerate(profiles)}
    options.sort(key=lambda item: (item["value"] != default_profile, order.get(item["value"], 99)))
    return {
        "available": True,
        "latency_ms": round((time.time() - started) * 1000, 1),
        "model_id": payload.get("model_id"),
        "state": payload.get("state"),
        "loaded": bool(payload.get("loaded")),
        "pid": payload.get("pid"),
        "profile": payload.get("profile"),
        "default_profile": default_profile,
        "profiles": profiles,
        "profile_options": options,
        "gpus": payload.get("gpus") or [],
        "gpu_free_mib": payload.get("gpu_free_mib"),
        "gpu_used_mib": payload.get("gpu_used_mib"),
        "idle_timeout_s": payload.get("idle_timeout_s"),
        "idle_for_s": payload.get("idle_for_s"),
        "uptime_s": payload.get("uptime_s"),
        "backend_port": payload.get("backend_port"),
        "last_error": payload.get("last_error"),
    }


def probe_service(name: str, service: dict, tunnel: tunnel_core.TunnelManager | None = None) -> dict:
    base = effective_base(service)
    explicit = bool((service.get("base_url") or "").strip())
    forward_up = None if explicit else (tunnel or active_tunnel()).forward_up(int(service["local_port"]))
    paths = service.get("health_paths") or ["/health", "/v1/models", "/"]
    started = time.time()
    last_error = ""
    last_status = None
    router: dict = {"available": False, "error": "服务不可达"}
    for path in paths:
        url = base + path
        try:
            status, _, body, _ = http_get(url, timeout=3.0, read_limit=512)
        except urllib.error.HTTPError as exc:  # pragma: no cover - http_get converts these
            status = exc.code
            body = b""
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            last_error = str(getattr(exc, "reason", exc))
            continue
        latency = round((time.time() - started) * 1000, 1)
        last_status = status
        if status < 500:
            note = "" if status < 400 else f"HTTP {status}（服务有响应，健康路径可能不同）"
            router = probe_router(base)
            return {
                "state": "online", "latency_ms": latency, "http_status": status,
                "checked_path": path, "note": note, "effective_base_url": base,
                "tunnel_forward_up": forward_up, "router": router,
            }
        last_error = f"HTTP {status}"
    latency = round((time.time() - started) * 1000, 1) if last_status else None
    if forward_up is False:
        state, note = "tunnel_down", "本地转发端口未监听（SSH 隧道未建立）"
    elif explicit:
        state, note = "unreachable", f"无法连接服务：{last_error or '无响应'}"
    else:
        state = "service_down"
        note = "隧道端口已监听但远程服务无响应（可能尚未启动/加载权重）"
        if last_error:
            note += f"；{last_error}"
    return {
        "state": state, "latency_ms": latency, "http_status": last_status,
        "checked_path": None, "note": note, "effective_base_url": base,
        "tunnel_forward_up": forward_up, "router": router,
    }


async def collect_status(target_id: str | None = None) -> dict:
    target = target_by_id(target_id)
    tid = target["id"]
    with STATUS_LOCK:
        cached = STATUS_CACHE.get("payload")
        if (cached and cached.get("target", {}).get("id") == tid
                and now() - STATUS_CACHE["at"] < float(
                    CONFIG["server"].get("status_cache_seconds", 2.0))):
            return cached

    services = resolved_services(tid)
    tunnel_manager = tunnel_for(tid)
    names = list(services)
    results = await asyncio.gather(*(
        asyncio.to_thread(probe_service, name, services[name], tunnel_manager) for name in names
    ))
    service_status = {}
    for name, result in zip(names, results):
        svc = services[name]
        service_status[name] = {
            **result,
            "label": svc.get("label", name),
            "kind": svc.get("kind", name),
            "target_id": tid,
            "local_port": svc.get("local_port"),
            "base_local_port": svc.get("base_local_port"),
            "remote_port": svc.get("remote_port"),
            "generate_paths": normalize_paths(svc),
        }
    if any(s.get("tunnel_forward_up") is False for s in service_status.values()):
        tunnel_manager.ensure_async()

    tunnel_status = tunnel_manager.status()
    tunnel_status["daemon"] = query_daemon(int(CONFIG["ssh"].get("daemon_status_port", 13099)))
    tunnel_status["forwarding"] = [
        f"127.0.0.1:{f['local_port']} -> {tunnel_manager.ssh_user}@{tunnel_manager.ssh_host}:{f['remote_port']}"
        for f in tunnel_status.get("forwards", []) if f.get("up")
    ]
    payload = {
        "timestamp": now(),
        "target": {"id": tid, "label": target.get("label") or tid,
                   "host": target.get("host"), "offset": target.get("local_port_offset", 0)},
        "targets": [
            {"id": t["id"], "label": t.get("label") or t["id"], "host": t.get("host"),
             "local_port_offset": t.get("local_port_offset", 0),
             "active": t["id"] == tid}
            for t in all_targets()
        ],
        "tunnel": tunnel_status,
        "services": service_status,
        "config_path": str(CONFIG_PATH),
        "output_dir": str(OUTPUT_DIR),
    }
    with STATUS_LOCK:
        STATUS_CACHE.update({"at": now(), "payload": payload})
    return payload


# --------------------------------------------------------------------------
# FastAPI app
# --------------------------------------------------------------------------
def warm_loop() -> None:
    while True:
        try:
            if CONFIG["server"].get("warm_tunnel", True):
                active_tunnel().ensure()
        except Exception as exc:  # noqa: BLE001
            log(f"warm loop error: {exc}")
        time.sleep(20)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    threading.Thread(target=warm_loop, daemon=True).start()
    log(f"console ready: http://{CONFIG['server'].get('host', '127.0.0.1')}:{CONFIG['server'].get('port', 8765)}/")
    log(f"targets: {[ (t['id'], t.get('host'), t.get('local_port_offset')) for t in all_targets() ]}")
    yield
    for manager in list(TUNNELS.values()):
        manager.stop()


app = FastAPI(title="MiniMax 本地控制台", lifespan=lifespan)


class GenerateBody(BaseModel):
    kind: str
    prompt: str = ""
    negative_prompt: str | None = None
    duration: float | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    fps: int | None = None
    style: str | None = None
    lyrics: str | None = None
    reference_image: str | None = None
    first_frame: str | None = None
    last_frame: str | None = None
    load_profile: str | None = None
    target: str | None = None


class TargetBody(BaseModel):
    id: str


class LoadBody(BaseModel):
    profile: str | None = None


class ServiceUpdate(BaseModel):
    base_url: str | None = None
    health_paths: list[str] | None = None
    generate_paths: list[str] | None = None
    payload_template: dict | None = None
    response_type: str | None = None
    timeout: float | None = None
    estimated_seconds: float | None = None


@app.get("/api/health")
def api_health():
    return {"ok": True, "service": "minimax-local-console", "version": "1.0.0"}


@app.get("/api/status")
async def api_status(target: str | None = None):
    return await collect_status(target)


@app.get("/api/targets")
def api_targets():
    targets = all_targets()
    active = active_target_id()
    return {
        "active": active,
        "targets": [
            {**t, "active": t["id"] == active,
             "local_ports": {name: int(svc.get("local_port") or 0)
                             for name, svc in resolved_services(t["id"]).items()}}
            for t in targets
        ],
    }


@app.post("/api/target")
def api_set_target(body: TargetBody):
    known = {t["id"] for t in all_targets()}
    if body.id not in known:
        raise HTTPException(status_code=400, detail=f"未知目标：{body.id}（可选 {sorted(known)}）")
    with CONFIG_LOCK:
        CONFIG["active_target"] = body.id
        RAW_CONFIG["active_target"] = body.id
        write_config()
    with STATUS_LOCK:
        STATUS_CACHE.update({"at": 0.0, "payload": None})
    manager = tunnel_for(body.id)
    manager.ensure_async()
    return {"ok": True, "active": body.id, "tunnel": manager.status()}


@app.post("/api/tunnel/ensure")
def api_tunnel_ensure(target: str | None = None):
    manager = tunnel_for(target)
    ok = manager.ensure()
    status = manager.status()
    status["daemon"] = query_daemon(int(CONFIG["ssh"].get("daemon_status_port", 13099)))
    return JSONResponse({"ok": ok, "tunnel": status}, status_code=200 if ok else 503)


def router_call(kind: str, path: str, body: dict | None = None,
                timeout: float = 20.0) -> tuple[int, dict]:
    service = service_for(kind)
    base = effective_base(service)
    if not (service.get("base_url") or "").strip():
        if not tunnel_for().forward_up(int(service["local_port"])):
            tunnel_for().ensure_async()
            raise HTTPException(status_code=503, detail="SSH 隧道未就绪，请先点“重连”")
    url = base + path
    if body is None:
        code, ctype, raw, _ = http_get(url, timeout=timeout, read_limit=1 << 20)
    else:
        code, ctype, raw, _ = http_post_json(url, body, timeout)
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    except ValueError:
        payload = {"detail": extract_excerpt(raw, ctype)}
    return code, payload


@app.get("/api/services/{kind}/router")
def api_router_status(kind: str):
    code, payload = router_call(kind, "/api/status")
    return JSONResponse(payload, status_code=code)


@app.get("/api/services/{kind}/profiles")
def api_router_profiles(kind: str):
    code, payload = router_call(kind, "/api/profiles")
    return JSONResponse(payload, status_code=code)


@app.post("/api/services/{kind}/load")
def api_router_load(kind: str, body: LoadBody | None = None):
    request = {}
    if body and body.profile:
        request["profile"] = body.profile
    code, payload = router_call(kind, "/api/load", request, timeout=600.0)
    with STATUS_LOCK:
        STATUS_CACHE.update({"at": 0.0, "payload": None})
    return JSONResponse(payload, status_code=code)


@app.post("/api/services/{kind}/unload")
def api_router_unload(kind: str):
    code, payload = router_call(kind, "/api/unload", {}, timeout=120.0)
    with STATUS_LOCK:
        STATUS_CACHE.update({"at": 0.0, "payload": None})
    return JSONResponse(payload, status_code=code)


@app.get("/api/config")
def api_config():
    active = active_target_id()
    resolved = resolved_services(active)
    services = {}
    for name, svc in resolved.items():
        raw = CONFIG.get("services", {}).get(name, {})
        services[name] = {
            "label": svc.get("label", name),
            "kind": svc.get("kind", name),
            "base_url": svc.get("base_url", ""),
            "effective_base_url": effective_base(svc),
            "local_port": svc.get("local_port"),
            "base_local_port": svc.get("base_local_port"),
            "remote_port": svc.get("remote_port"),
            "health_paths": raw.get("health_paths") or [],
            "generate_paths": normalize_paths(svc),
            "payload_template": raw.get("payload_template") or {},
            "options": raw.get("options") or {},
            "response_type": raw.get("response_type", "auto"),
            "timeout": raw.get("timeout"),
            "estimated_seconds": raw.get("estimated_seconds"),
        }
    ssh = CONFIG["ssh"]
    server = CONFIG["server"]
    return {
        "services": services,
        "target": {"id": active, "label": target_by_id(active).get("label") or active},
        "targets": [
            {"id": t["id"], "label": t.get("label") or t["id"], "host": t.get("host"),
             "local_port_offset": t.get("local_port_offset", 0), "active": t["id"] == active,
             "local_ports": {name: int(svc.get("local_port") or 0)
                             for name, svc in resolved_services(t["id"]).items()}}
            for t in all_targets()
        ],
        "ssh": {
            "user": ssh.get("user"),
            "host": ssh.get("host"),
            "key": ssh.get("key"),
            "daemon_status_port": ssh.get("daemon_status_port"),
            "watchdog_interval": ssh.get("watchdog_interval"),
        },
        "server": {
            "host": server.get("host"),
            "port": server.get("port"),
            "output_dir": str(OUTPUT_DIR),
        },
        "config_path": str(CONFIG_PATH),
    }


@app.put("/api/services/{kind}")
def api_update_service(kind: str, update: ServiceUpdate):
    service_for(kind)
    with CONFIG_LOCK:
        svc = CONFIG["services"][kind]
        raw = RAW_CONFIG["services"][kind]
        if update.base_url is not None:
            value = update.base_url.strip()
            if value and not value.startswith(("http://", "https://")):
                raise HTTPException(status_code=400, detail="base_url 必须以 http:// 或 https:// 开头")
            svc["base_url"] = value
            raw["base_url"] = value
        if update.health_paths is not None:
            paths = [p.strip() for p in update.health_paths if p.strip()]
            if not paths:
                raise HTTPException(status_code=400, detail="health_paths 不能为空")
            svc["health_paths"] = paths
            raw["health_paths"] = paths
        if update.generate_paths is not None:
            paths = [p.strip() for p in update.generate_paths if p.strip()]
            if not paths:
                raise HTTPException(status_code=400, detail="generate_paths 不能为空")
            for path in paths:
                if not path.startswith("/"):
                    raise HTTPException(status_code=400, detail=f"路径应以 / 开头：{path}")
            svc["generate_paths"] = paths
            raw["generate_paths"] = paths
        if update.payload_template is not None:
            if not isinstance(update.payload_template, dict) or not update.payload_template:
                raise HTTPException(status_code=400, detail="payload_template 必须是非空 JSON 对象")
            svc["payload_template"] = update.payload_template
            raw["payload_template"] = update.payload_template
        if update.response_type is not None:
            if update.response_type not in ("auto", "json", "binary"):
                raise HTTPException(status_code=400, detail="response_type 只能是 auto/json/binary")
            svc["response_type"] = update.response_type
            raw["response_type"] = update.response_type
        if update.timeout is not None:
            if not 10 <= update.timeout <= 7200:
                raise HTTPException(status_code=400, detail="timeout 必须在 10–7200 秒之间")
            svc["timeout"] = update.timeout
            raw["timeout"] = update.timeout
        if update.estimated_seconds is not None:
            svc["estimated_seconds"] = max(1.0, update.estimated_seconds)
            raw["estimated_seconds"] = svc["estimated_seconds"]
        write_config()
    STATUS_CACHE.update({"at": 0.0, "payload": None})
    return {"ok": True, "service": api_config()["services"][kind]}


@app.post("/api/generate")
def api_generate(body: GenerateBody):
    kind = body.kind
    target_id = body.target or active_target_id()
    if target_id not in {t["id"] for t in all_targets()}:
        raise HTTPException(status_code=400, detail=f"未知目标：{target_id}")
    service = service_for(kind, target_id)
    params = body.model_dump(exclude_none=True)
    params.pop("kind", None)
    params.pop("target", None)
    params["load_profile"] = (params.get("load_profile") or "").strip()
    if not params["load_profile"]:
        params.pop("load_profile")
    require_param(kind, params)
    est = float(service.get("estimated_seconds") or 60)
    task = STORE.create(kind, public_params(kind, params), params, est, target_id)
    task_id = task["id"]
    EXECUTOR.submit(generate_worker, task_id)
    log(f"queued task {task_id} kind={kind} target={target_id} "
        f"profile={params.get('load_profile') or '(router default)'}")
    return JSONResponse({"task_id": task_id, "task": public_task(task)}, status_code=202)


@app.get("/api/tasks")
def api_tasks(limit: int = 100, kind: str | None = None):
    limit = max(1, min(limit, STORE.max_tasks))
    return {"tasks": STORE.list(limit=limit, kind=kind)}


@app.get("/api/tasks/{task_id}")
def api_task(task_id: str):
    task = STORE.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return public_task(task)


def iter_file(path: Path, start: int, length: int, chunk_size: int = 1 << 20):
    with open(path, "rb") as handle:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


@app.get("/api/tasks/{task_id}/file")
def api_task_file(task_id: str, request: Request):
    task = STORE.get(task_id)
    if task is None or not task.get("file"):
        raise HTTPException(status_code=404, detail="任务不存在或还没有产物")
    info = task["file"]
    path = OUTPUT_DIR / info["name"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="产物文件已被删除")
    size = path.stat().st_size
    media_type = info.get("mime") or "application/octet-stream"
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": f'inline; filename="{info["name"]}"',
        "Cache-Control": "no-store",
    }
    range_header = request.headers.get("range")
    if range_header:
        match = re.match(r"bytes=(\d*)-(\d*)", range_header)
        if not match:
            raise HTTPException(status_code=416, detail="无法解析 Range")
        start_text, end_text = match.groups()
        if start_text:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
        else:
            length = int(end_text)
            start = max(0, size - length)
            end = size - 1
        if start >= size or end < start:
            return JSONResponse({"detail": "Range 越界"}, status_code=416,
                                headers={"Content-Range": f"bytes */{size}"})
        end = min(end, size - 1)
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(end - start + 1)
        return StreamingResponse(iter_file(path, start, end - start + 1),
                                 status_code=206, media_type=media_type, headers=headers)
    headers["Content-Length"] = str(size)
    return StreamingResponse(iter_file(path, 0, size), media_type=media_type, headers=headers)


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


if __name__ == "__main__":
    server_cfg = CONFIG["server"]
    uvicorn.run(app, host=str(server_cfg.get("host", "127.0.0.1")),
                port=int(server_cfg.get("port", 8765)), log_level="info")
