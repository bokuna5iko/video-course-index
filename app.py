"""Локальный плеер-индекс для длинных курсов: главы, свои закладки и поиск по транскрипту."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
CACHE = ROOT / "cache"
MEDIA_DIR = ROOT / "media"
STORE_PATH = ROOT / "chapters.json"
HOST = "127.0.0.1"
PORT = 8766

MEDIA: dict[str, dict] = {}
STORE_LOCK = threading.Lock()
PREPARE_LOCK = threading.Lock()
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TEXT_SUBS = {"ass", "ssa", "subrip", "webvtt", "mov_text"}


# ---------- хранилище глав ----------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_store() -> dict:
    if not STORE_PATH.exists():
        return {"last": None, "videos": {}}
    data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
    data.setdefault("last", None)
    data.setdefault("videos", {})
    return data


def save_store(data: dict) -> None:
    STORE_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def video_key(path: Path) -> str:
    return path.name


def chapter_id(video: str, time: float, title: str) -> str:
    raw = f"{video}|{time:.3f}|{title}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def clean_title(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def chapters_of(data: dict, video: str) -> list[dict]:
    return data["videos"].get(video, {}).get("entries", [])


def sorted_chapters(entries: list[dict]) -> list[dict]:
    return sorted(entries, key=lambda item: (item["time"], item["title"]))


def upsert_chapter(video: str, time: float, title: str, entry_id: str | None = None) -> list[dict]:
    clean = clean_title(title)
    if not clean:
        raise ValueError("Название не может быть пустым.")
    with STORE_LOCK:
        data = load_store()
        bucket = data["videos"].setdefault(video, {"title": video, "entries": []})
        entries = bucket["entries"]
        if entry_id:
            for entry in entries:
                if entry["id"] == entry_id:
                    entry["title"] = clean
                    if time >= 0:
                        entry["time"] = round(float(time), 3)
                    entry["updated"] = now_iso()
                    save_store(data)
                    return sorted_chapters(entries)
            raise KeyError("Закладки нет.")
        new_id = chapter_id(video, float(time), clean)
        for entry in entries:
            if entry["id"] == new_id:
                entry["title"] = clean
                entry["updated"] = now_iso()
                save_store(data)
                return sorted_chapters(entries)
        entries.append(
            {
                "id": new_id,
                "time": round(float(time), 3),
                "title": clean,
                "created": now_iso(),
            }
        )
        save_store(data)
        return sorted_chapters(entries)


def delete_chapter(video: str, entry_id: str) -> list[dict]:
    with STORE_LOCK:
        data = load_store()
        bucket = data["videos"].get(video)
        if not bucket:
            raise KeyError("Видео не найдено.")
        kept = [entry for entry in bucket["entries"] if entry["id"] != entry_id]
        if len(kept) == len(bucket["entries"]):
            raise KeyError("Закладки нет.")
        bucket["entries"] = kept
        save_store(data)
        return sorted_chapters(kept)


def import_container_chapters(video: str, info: dict) -> list[dict]:
    """Главы, вшитые в сам файл (ffprobe их видит) — берём, если своих ещё нет."""
    with STORE_LOCK:
        data = load_store()
        bucket = data["videos"].setdefault(video, {"title": video, "entries": []})
        if bucket["entries"]:
            return sorted_chapters(bucket["entries"])
        for item in info.get("chapters") or []:
            title = clean_title((item.get("tags") or {}).get("title", ""))
            if not title:
                continue
            bucket["entries"].append(
                {
                    "id": chapter_id(video, float(item["start_time"]), title),
                    "time": round(float(item["start_time"]), 3),
                    "title": title,
                    "created": now_iso(),
                }
            )
        save_store(data)
        return sorted_chapters(bucket["entries"])


def remember_last(path: Path) -> None:
    with STORE_LOCK:
        data = load_store()
        try:
            data["last"] = path.resolve().relative_to(ROOT).as_posix()
        except ValueError:
            data["last"] = str(path)
        save_store(data)


# ---------- субтитры ----------

def parse_ass_time(value: str) -> float:
    hours, minutes, seconds = value.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def ass_to_text(text: str) -> str:
    text = re.sub(r"\{[^}]*\\p[1-9][^}]*\}.*?\{[^}]*\\p0[^}]*\}", " ", text)
    if re.search(r"\{[^}]*\\p[1-9]", text):
        return ""
    text = text.replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
    text = re.sub(r"\{[^}]*\}", "", text)
    text = text.replace("\\{", "{").replace("\\}", "}").replace("\\'", "'")
    return re.sub(r"\s+", " ", text).strip()


def parse_ass(script: str) -> list[dict]:
    cues: list[dict] = []
    for line in script.splitlines():
        if not line.startswith("Dialogue:"):
            continue
        parts = line[len("Dialogue:") :].lstrip().split(",", 9)
        if len(parts) < 10:
            continue
        _layer, start, end, _style, _name, _ml, _mr, _mv, _effect, raw = parts
        text = ass_to_text(raw)
        if not text:
            continue
        cues.append(
            {
                "start": round(parse_ass_time(start), 3),
                "end": round(parse_ass_time(end), 3),
                "text": text,
            }
        )
    cues.sort(key=lambda cue: (cue["start"], cue["end"]))
    return cues


def _overlap_len(prev: list[str], words: list[str]) -> int:
    """Сколько первых слов повтора — хвост предыдущей реплики (катящиеся субтитры)."""
    limit = min(len(prev), len(words))
    for k in range(limit, 0, -1):
        if prev[-k:] == words[:k]:
            return k
    return 0


def build_segments(cues: list[dict], target: int = 14, pause: float = 1.0) -> list[dict]:
    """Склеивает катящиеся авто-субтитры в читаемые строки без троекратных повторов."""
    segments: list[dict] = []
    buf: list[str] = []
    buf_start = 0.0
    prev_words: list[str] = []
    last_end = 0.0
    for cue in cues:
        words = cue["text"].split()
        if not words:
            continue
        skip = _overlap_len(prev_words, words)
        fresh = words[skip:]
        prev_words = words
        if not fresh:
            last_end = max(last_end, cue["end"])
            continue
        if buf and cue["start"] - last_end > pause and len(buf) >= 4:
            segments.append({"start": round(buf_start, 3), "end": round(last_end, 3), "text": " ".join(buf)})
            buf = []
        if not buf:
            buf_start = cue["start"]
        buf.extend(fresh)
        last_end = cue["end"]
        if len(buf) >= target:
            segments.append({"start": round(buf_start, 3), "end": round(last_end, 3), "text": " ".join(buf)})
            buf = []
    if buf:
        segments.append({"start": round(buf_start, 3), "end": round(last_end, 3), "text": " ".join(buf)})
    return segments


# ---------- медиа ----------

def run_cmd(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )


def probe(path: Path) -> dict:
    result = run_cmd(
        [
            "ffprobe", "-hide_banner", "-v", "error",
            "-show_streams", "-show_format", "-show_chapters", "-of", "json", str(path),
        ]
    )
    return json.loads(result.stdout)


def pick_subtitle(streams: list[dict]) -> dict | None:
    subs = [
        stream for stream in streams
        if stream.get("codec_type") == "subtitle" and stream.get("codec_name") in TEXT_SUBS
    ]
    if not subs:
        return None

    def score(stream: dict) -> int:
        tags = stream.get("tags") or {}
        value = 0
        if str(tags.get("language") or "").lower().startswith("ru"):
            value += 10
        if stream.get("disposition", {}).get("default"):
            value += 1
        return value

    return max(subs, key=score)


def extract_cues(path: Path, stream_index: int) -> list[dict]:
    result = run_cmd(
        ["ffmpeg", "-hide_banner", "-v", "error", "-i", str(path), "-map", f"0:{stream_index}", "-f", "ass", "-"]
    )
    return parse_ass(result.stdout)


SIDECAR_SUBS = (".ru.vtt", ".vtt", ".ru.srt", ".srt", ".ass", ".ssa")


def sidecar_cues(path: Path) -> list[dict] | None:
    """Субтитры рядом с видео читаются точнее, чем вшитые в контейнер."""
    for ext in SIDECAR_SUBS:
        candidate = path.with_suffix(ext)
        if not candidate.exists():
            continue
        try:
            cues = extract_cues(candidate, 0)
        except subprocess.CalledProcessError:
            continue
        if cues:
            return cues
    return None


def media_key(path: Path) -> str:
    stat = path.stat()
    raw = f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def browser_ready(video_codec: str, audio_codec: str, container: str) -> bool:
    return (
        video_codec == "h264"
        and audio_codec in {"aac", "mp3"}
        and ("mp4" in container or "mov" in container)
    )


def ensure_playable(path: Path, info: dict, key: str) -> Path:
    streams = info["streams"]
    container = info.get("format", {}).get("format_name", "")
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video and browser_ready(
        video.get("codec_name", ""), (audio or {}).get("codec_name", ""), container
    ):
        return path

    CACHE.mkdir(parents=True, exist_ok=True)
    target = CACHE / f"{key}.mp4"
    flag = CACHE / f"{key}.ok"
    if target.exists() and flag.exists() and target.stat().st_size > 0:
        return target

    if shutil.disk_usage(ROOT).free < path.stat().st_size + 400_000_000:
        raise RuntimeError("Мало места на диске для копии видео.")

    partial = CACHE / f"{key}.part.mp4"
    if partial.exists():
        partial.unlink()
    copy_ok = (
        (video or {}).get("codec_name") == "h264"
        and (audio or {}).get("codec_name") in {"aac", "mp3"}
    )
    print(f"Готовлю копию для браузера: {path.name}", flush=True)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-v", "error", "-i", str(path), "-map", "0:v:0"]
    if audio:
        cmd += ["-map", "0:a:0"]
    cmd += ["-sn"]
    if copy_ok:
        cmd += ["-c", "copy"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k"]
    cmd += ["-movflags", "+faststart", str(partial)]
    run_cmd(cmd)
    partial.replace(target)
    flag.write_text("ok", encoding="utf-8")
    print(f"Копия готова: {target.name}", flush=True)
    return target


def prepare_media(path: Path) -> dict:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise RuntimeError("Не найден ffmpeg.")
    if not path.exists() or not path.is_file():
        raise FileNotFoundError("Файл не найден.")
    with PREPARE_LOCK:
        info = probe(path)
        key = media_key(path)
        cues: list[dict] = sidecar_cues(path) or []
        if not cues:
            subtitle = pick_subtitle(info["streams"])
            if subtitle is not None:
                try:
                    cues = extract_cues(path, int(subtitle["index"]))
                except subprocess.CalledProcessError:
                    cues = []
        segments = build_segments(cues)
        playable = ensure_playable(path, info, key)
        duration = float(info.get("format", {}).get("duration") or (segments[-1]["end"] if segments else 0))
        MEDIA[key] = {"path": playable, "source": path}
        video = video_key(path)
        chapters = import_container_chapters(video, info)
        remember_last(path)
        return {
            "id": key,
            "video": video,
            "title": path.name,
            "duration": duration,
            "mediaUrl": f"/api/media/{key}",
            "cues": segments,
            "chapters": chapters,
        }


def browse_file() -> str | None:
    start = str(MEDIA_DIR if MEDIA_DIR.exists() else Path.home() / "Downloads").replace("'", "''")
    script = f"""
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
Add-Type -AssemblyName System.Windows.Forms
$dlg = New-Object System.Windows.Forms.OpenFileDialog
$dlg.InitialDirectory = '{start}'
$dlg.Filter = 'Видео|*.mp4;*.mkv;*.webm;*.mov|Все файлы|*.*'
$dlg.Title = 'Открыть видео'
[void]$dlg.ShowDialog()
if ($dlg.FileName) {{ Write-Output $dlg.FileName }}
"""
    result = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", "-"],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    chosen = (result.stdout or "").strip()
    return chosen or None


def last_video() -> str | None:
    with STORE_LOCK:
        data = load_store()
    value = data.get("last")
    if not value:
        return None
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = ROOT / candidate
    return str(candidate) if candidate.exists() else None


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        if args and str(args[0]).startswith(("GET /api/media", "HEAD /api/media")):
            return
        super().log_message(fmt, *args)

    def do_GET(self) -> None:
        self.route(head=False)

    def do_HEAD(self) -> None:
        self.route(head=True)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/browse":
                self.send_json(200, {"path": browse_file()})
                return
            if path == "/api/open":
                body = self.read_json()
                target = Path(body.get("path", ""))
                if not target.is_absolute():
                    target = ROOT / target
                self.send_json(200, prepare_media(target))
                return
            if path == "/api/chapters":
                body = self.read_json()
                entries = upsert_chapter(
                    str(body.get("video", "")),
                    float(body.get("time", 0)),
                    str(body.get("title", "")),
                    body.get("id") or None,
                )
                self.send_json(200, {"entries": entries})
                return
        except Exception as exc:  # noqa: BLE001 — текст показываем в интерфейсе
            self.send_json(400, {"error": str(exc)})
            return
        self.send_json(404, {"error": f"Неизвестный запрос: {path}"})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/api/chapters":
            self.send_json(404, {"error": "Неизвестный запрос."})
            return
        query = parse_qs(parsed.query)
        try:
            entries = delete_chapter(
                query.get("video", [""])[0], query.get("id", [""])[0]
            )
        except KeyError as exc:
            self.send_json(404, {"error": str(exc).strip("'")})
            return
        self.send_json(200, {"entries": entries})

    def route(self, *, head: bool) -> None:
        path = unquote(urlparse(self.path).path)
        query = parse_qs(urlparse(self.path).query)
        if path in {"/", "/index.html"}:
            page = (STATIC / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head:
                self.wfile.write(page)
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api/chapters":
            video = query.get("video", [""])[0]
            with STORE_LOCK:
                data = load_store()
            self.send_json(200, {"entries": sorted_chapters(chapters_of(data, video))})
            return
        if path == "/api/last":
            self.send_json(200, {"path": last_video()})
            return
        if path.startswith("/api/media/"):
            key = path.rsplit("/", 1)[-1]
            item = MEDIA.get(key)
            if item is None or not Path(item["path"]).exists():
                self.send_json(404, {"error": "Сначала открой видео."})
                return
            self.serve_file(Path(item["path"]), "video/mp4", head=head)
            return
        self.send_json(404, {"error": "Не найдено."})

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw.decode("utf-8")) if raw else {}

    def send_json(self, code: int, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def serve_file(self, path: Path, content_type: str, *, head: bool) -> None:
        size = path.stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header:
            match = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
            if match is None:
                self.send_error(416)
                return
            start_s, end_s = match.group(1), match.group(2)
            if start_s == "":
                start = max(0, size - int(end_s or 0))
            else:
                start = int(start_s)
                end = int(end_s) if end_s else size - 1
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head:
            return
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                remaining -= len(chunk)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Плеер-индекс: главы, закладки, поиск по транскрипту")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--video", type=str, default=None, help="Открыть этот файл сразу")
    args = parser.parse_args()
    STATIC.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    if args.video:
        try:
            prepare_media(Path(args.video))
        except Exception as exc:  # noqa: BLE001
            print(f"Не открылось: {exc}", flush=True)
    server = ThreadingHTTPServer((HOST, args.port), Handler)
    url = f"http://{HOST}:{args.port}"
    print(f"Плеер-индекс: {url}", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлено.", flush=True)


if __name__ == "__main__":
    main()
