from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[5]
MEDIA_ROOT = Path(os.getenv("HOSTRA_MEDIA_ROOT", ROOT / "storage" / "media-library")).expanduser()
GST_LAUNCH = os.getenv("GST_LAUNCH", "gst-launch-1.0")
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
CATEGORY_DIRS = {
    "customer_reply": ("01_customer_reply", "customer_reply", "trả lời khách hàng", "tra loi khach hang"),
    "script": ("02_script", "script", "theo kịch bản", "theo kich ban"),
    "off_script_reaction": ("03_off_script_reaction", "off_script_reaction", "phản ứng ngoài kịch bản", "phan ung ngoai kich ban"),
}
CATEGORY_LABELS = {"customer_reply": "Trả lời khách hàng", "script": "Theo kịch bản", "off_script_reaction": "Phản ứng ngoài kịch bản"}
PRIORITY = {"off_script_reaction": 30, "customer_reply": 20, "script": 10}


def natural_key(path: Path) -> tuple[Any, ...]:
    return tuple(int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", path.stem))


def resolve_category_dir(category: str) -> Path:
    base = MEDIA_ROOT
    aliases = CATEGORY_DIRS[category]
    if base.exists():
        children = {child.name.casefold(): child for child in base.iterdir() if child.is_dir()}
        for alias in aliases:
            if alias.casefold() in children:
                return children[alias.casefold()]
    return base / aliases[0]


class EnqueueRequest(BaseModel):
    category: str
    filename: str = Field(min_length=1)


class PlaybackEngine:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.script_queue: deque[dict[str, str]] = deque()
        self.priority_queue: list[tuple[int, int, dict[str, str]]] = []
        self.sequence = 0
        self.process: subprocess.Popen[str] | None = None
        self.worker: threading.Thread | None = None
        self.running = False
        self.stop_requested = False
        self.current: dict[str, str] | None = None
        self.last_error: str | None = None
        self.started_at: float | None = None
        self.completed = 0

    def scan(self) -> dict[str, list[dict[str, str]]]:
        result: dict[str, list[dict[str, str]]] = {}
        for category in CATEGORY_DIRS:
            folder = resolve_category_dir(category)
            clips = []
            if folder.exists():
                for path in sorted(folder.iterdir(), key=natural_key):
                    if path.is_file() and path.suffix.casefold() in VIDEO_EXTENSIONS:
                        clips.append({"category": category, "filename": path.name, "path": str(path), "label": CATEGORY_LABELS[category]})
            result[category] = clips
        return result

    def start(self) -> dict[str, Any]:
        if shutil.which(GST_LAUNCH) is None:
            raise RuntimeError(f"Không tìm thấy {GST_LAUNCH}. Hãy kiểm tra GStreamer/PATH.")
        clips = self.scan()["script"]
        if not clips:
            raise RuntimeError(f"Không tìm thấy video trong thư mục {resolve_category_dir('script')}")
        with self.lock:
            if self.running:
                return self.status()
            if self.worker and self.worker.is_alive():
                raise RuntimeError("Phiên phát trước đang dừng. Đợi một chút rồi nhấn START lại.")
            self.script_queue = deque(clips)
            # Preserve priority clips queued before START.
            self.stop_requested = False
            self.running = True
            self.last_error = None
            self.completed = 0
            self.started_at = time.time()
            self.worker = threading.Thread(target=self._run, daemon=True, name="hostra-playout")
            self.worker.start()
            return self.status()

    def enqueue(self, category: str, filename: str) -> dict[str, Any]:
        if category not in ("customer_reply", "off_script_reaction"):
            raise ValueError("Chỉ có thể ưu tiên video trả lời khách hàng hoặc phản ứng ngoài kịch bản.")
        matches = [clip for clip in self.scan()[category] if clip["filename"] == filename]
        if not matches:
            raise FileNotFoundError(f"Không tìm thấy {filename} trong nhóm {category}.")
        with self.lock:
            self.sequence += 1
            self.priority_queue.append((PRIORITY[category], self.sequence, matches[0]))
            self.priority_queue.sort(key=lambda item: (-item[0], item[1]))
            return self.status()

    def skip(self) -> dict[str, Any]:
        with self.lock:
            process = self.process
        if process and process.poll() is None:
            process.terminate()
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self.lock:
            self.stop_requested = True
            process = self.process
            self.running = False
        if process and process.poll() is None:
            process.terminate()
        return self.status()

    def _next_clip(self) -> dict[str, str] | None:
        with self.lock:
            if self.priority_queue:
                return self.priority_queue.pop(0)[2]
            if self.script_queue:
                return self.script_queue.popleft()
            return None

    def _run(self) -> None:
        try:
            while True:
                with self.lock:
                    if self.stop_requested:
                        break
                clip = self._next_clip()
                if clip is None:
                    break
                path = Path(clip["path"])
                uri = "file://" + quote(str(path.resolve()))
                with self.lock:
                    self.current = clip
                process = subprocess.Popen([GST_LAUNCH, "-q", "playbin", f"uri={uri}"], text=True)
                with self.lock:
                    self.process = process
                return_code = process.wait()
                with self.lock:
                    self.process = None
                    if self.stop_requested:
                        break
                    if return_code == 0:
                        self.completed += 1
                    elif return_code not in (-15, 143):
                        self.last_error = f"GStreamer kết thúc {path.name} với exit code {return_code}"
                        break
            with self.lock:
                self.running = False
                self.current = None
        except Exception as exc:
            with self.lock:
                self.last_error = str(exc)
                self.running = False
                self.current = None

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {
                "running": self.running, "current": self.current,
                "script_remaining": len(self.script_queue),
                "priority_queue": [item[2] for item in self.priority_queue],
                "completed": self.completed, "last_error": self.last_error,
                "media_root": str(MEDIA_ROOT), "started_at": self.started_at,
            }


engine = PlaybackEngine()
app = FastAPI(title="HOSTRA Media Player", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8765", "http://localhost:8765"], allow_methods=["*"], allow_headers=["*"])


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "hostra-media-player"}


@app.get("/api/media")
def media() -> dict[str, Any]:
    return {"media_root": str(MEDIA_ROOT), "categories": engine.scan()}


@app.get("/api/playback/status")
def playback_status() -> dict[str, Any]:
    return engine.status()


@app.post("/api/playback/start")
def playback_start() -> dict[str, Any]:
    try:
        return engine.start()
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/playback/stop")
def playback_stop() -> dict[str, Any]:
    return engine.stop()


@app.post("/api/playback/skip")
def playback_skip() -> dict[str, Any]:
    return engine.skip()


@app.post("/api/playback/enqueue")
def playback_enqueue(request: EnqueueRequest) -> dict[str, Any]:
    try:
        return engine.enqueue(request.category, request.filename)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


WEB_DIR = Path(__file__).resolve().parents[1] / "frontend"
app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="frontend")
