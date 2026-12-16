#!/usr/bin/env python3
"""Локальний вебсервер: HTML-оболонка для yt-dlp.

Запуск:
    ./server.py

Відкриває http://127.0.0.1:8642 — встав посилання, обери якість,
файл прилітає через звичайне завантаження в браузері.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, quote

HOST = "127.0.0.1"
PORT = 8642
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
PID_FILE = os.path.join(BASE_DIR, ".server.pid")

JOBS = {}
JOBS_LOCK = threading.Lock()

PERCENT_RE = re.compile(r"\[download\]\s+([\d.]+)%")
FILEPATH_PREFIX = "FILEPATH::"


def check_deps():
    missing = [t for t in ("yt-dlp", "ffmpeg") if shutil.which(t) is None]
    if missing:
        print("Не знайдено: " + ", ".join(missing) + ". Встанови, напр.: sudo pacman -S " + " ".join(missing))
        sys.exit(1)


def content_disposition_header(filename):
    # http.server encodes header values as latin-1, so a raw non-ASCII
    # filename (e.g. кириличні назви відео) throws UnicodeEncodeError mid-way
    # through sending headers. RFC 6266 filename* carries the real UTF-8 name;
    # filename= stays a safe ASCII fallback for clients that ignore filename*.
    root, ext = os.path.splitext(filename)
    ascii_root = re.sub(r"[^\x20-\x7e]", "_", root).strip("_ ") or "video"
    ascii_name = f"{ascii_root}{ext}"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


def build_quality_options(info):
    heights = sorted(
        {f["height"] for f in info.get("formats", [])
         if f.get("height") and f.get("vcodec") not in (None, "none")},
        reverse=True,
    )
    options = [{"value": "auto", "label": "Найкраща якість (авто)", "selector": "bv*+ba/b"}]
    for h in heights:
        options.append({
            "value": str(h),
            "label": f"{h}p",
            "selector": f"bv*[height<={h}]+ba/b[height<={h}]",
        })
    options.append({"value": "audio", "label": "Тільки аудіо (MP3)", "selector": "ba/b"})
    return options


def run_download_job(job_id, url, quality):
    job = JOBS[job_id]
    tmp_dir = job["tmp_dir"]
    out_template = os.path.join(tmp_dir, "%(title).150s.%(ext)s")

    selector = job["selector"]
    cmd = ["yt-dlp", "--newline", "-o", out_template,
           "--print", "after_move:" + FILEPATH_PREFIX + "%(filepath)s"]

    if quality == "audio":
        cmd += ["-f", selector, "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    else:
        cmd += ["-f", selector, "--merge-output-format", "mp4"]

    cmd.append(url)

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )

    last_lines = []
    filepath = None
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            if line.startswith(FILEPATH_PREFIX):
                filepath = line[len(FILEPATH_PREFIX):]
                continue
            last_lines.append(line)
            last_lines[:] = last_lines[-30:]

            match = PERCENT_RE.search(line)
            with JOBS_LOCK:
                if match:
                    job["percent"] = int(float(match.group(1)))
                    job["status"] = "downloading"
                elif any(tag in line for tag in ("[Merger]", "[ExtractAudio]", "[VideoConvertor]", "[Fixup")):
                    job["status"] = "processing"
    finally:
        proc.wait()

    with JOBS_LOCK:
        if proc.returncode == 0 and filepath and os.path.isfile(filepath):
            job["status"] = "done"
            job["percent"] = 100
            job["filepath"] = filepath
            job["filename"] = os.path.basename(filepath)
        else:
            job["status"] = "error"
            job["error"] = "\n".join(last_lines[-15:]) or "Невідома помилка завантаження."

    schedule_cleanup(job_id)


def schedule_cleanup(job_id, delay=1800):
    def _cleanup():
        with JOBS_LOCK:
            job = JOBS.pop(job_id, None)
        if job and job.get("tmp_dir"):
            shutil.rmtree(job["tmp_dir"], ignore_errors=True)
    threading.Timer(delay, _cleanup).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, payload, code=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/":
                return self._serve_static("index.html")
            if path == "/api/formats":
                return self._handle_formats(qs)
            if path == "/api/progress":
                return self._handle_progress(qs)
            if path == "/api/file":
                return self._handle_file(qs)
            return self._serve_static(path.lstrip("/"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._safe_error(500, str(e))

    def do_POST(self):
        try:
            if self.path == "/api/start":
                return self._handle_start()
            self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._safe_error(500, str(e))

    def _safe_error(self, code, message):
        if getattr(self, "_response_started", False):
            # Заголовки вже пішли в сокет — другу відповідь надсилати не можна.
            return
        # BaseHTTPRequestHandler buffers status line + headers in
        # self._headers_buffer until end_headers() flushes it. If a prior
        # send_header() call threw partway through (e.g. a bad header value),
        # stale entries stay in that buffer and would get flushed together
        # with this fallback response, producing duplicate headers
        # (this is exactly what caused ERR_RESPONSE_HEADERS_MULTIPLE_CONTENT_LENGTH).
        if hasattr(self, "_headers_buffer"):
            self._headers_buffer = []
        try:
            self._send_json({"error": message}, code)
        except Exception:
            pass

    def _serve_static(self, rel_path):
        full = os.path.normpath(os.path.join(STATIC_DIR, rel_path))
        if not full.startswith(STATIC_DIR) or not os.path.isfile(full):
            self.send_error(404)
            return
        with open(full, "rb") as f:
            body = f.read()
        self.send_response(200)
        ctype = "text/html; charset=utf-8" if full.endswith(".html") else "application/octet-stream"
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._response_started = True
        self.wfile.write(body)

    def _handle_formats(self, qs):
        url = (qs.get("url") or [""])[0].strip()
        if not url:
            return self._send_json({"error": "Порожнє посилання"}, 400)
        try:
            result = subprocess.run(
                ["yt-dlp", "-j", "--no-playlist", url],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode != 0:
                return self._send_json({"error": result.stderr.strip()[-500:] or "Не вдалося обробити посилання"}, 400)
            info = json.loads(result.stdout)
        except subprocess.TimeoutExpired:
            return self._send_json({"error": "Час очікування вичерпано"}, 504)
        except json.JSONDecodeError:
            return self._send_json({"error": "Неочікувана відповідь yt-dlp"}, 502)

        options = build_quality_options(info)
        return self._send_json({"title": info.get("title", url), "options": options})

    def _handle_start(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._send_json({"error": "Некоректні дані"}, 400)

        url = (data.get("url") or "").strip()
        quality = (data.get("quality") or "auto").strip()
        if not url:
            return self._send_json({"error": "Порожнє посилання"}, 400)

        try:
            result = subprocess.run(
                ["yt-dlp", "-j", "--no-playlist", url],
                capture_output=True, text=True, timeout=30,
            )
            info = json.loads(result.stdout) if result.returncode == 0 else {}
        except Exception:
            info = {}

        options = build_quality_options(info)
        selector = next((o["selector"] for o in options if o["value"] == quality), "bv*+ba/b")

        job_id = uuid.uuid4().hex
        tmp_dir = tempfile.mkdtemp(prefix="ytdl_")
        with JOBS_LOCK:
            JOBS[job_id] = {
                "status": "starting", "percent": 0, "tmp_dir": tmp_dir,
                "selector": selector, "filepath": None, "filename": None, "error": None,
            }

        thread = threading.Thread(target=run_download_job, args=(job_id, url, quality), daemon=True)
        thread.start()

        return self._send_json({"job": job_id})

    def _handle_progress(self, qs):
        job_id = (qs.get("job") or [""])[0]
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job:
                return self._send_json({"error": "Невідоме завдання"}, 404)
            payload = {
                "status": job["status"],
                "percent": job["percent"],
                "filename": job["filename"],
                "error": job["error"],
            }
        return self._send_json(payload)

    def _handle_file(self, qs):
        job_id = (qs.get("job") or [""])[0]
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job or job["status"] != "done" or not job["filepath"]:
            self.send_error(404)
            return

        filepath = job["filepath"]
        filename = job["filename"]
        try:
            size = os.path.getsize(filepath)
        except OSError:
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", content_disposition_header(filename))
        self.end_headers()
        self._response_started = True

        # Файл навмисно НЕ видаляється тут: повторний/паралельний запит на
        # той самий job (напр. подвійне спрацювання авто-завантаження в
        # фоновій вкладці) мусить мати змогу так само прочитати файл.
        # Прибирання тимчасової папки робить schedule_cleanup() за таймером.
        try:
            with open(filepath, "rb") as f:
                shutil.copyfileobj(f, self.wfile)
        except (BrokenPipeError, ConnectionResetError):
            pass


def pid_is_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def already_running():
    if not os.path.isfile(PID_FILE):
        return None
    try:
        pid = int(open(PID_FILE).read().strip())
    except (ValueError, OSError):
        return None
    return pid if pid_is_alive(pid) else None


def main():
    check_deps()

    existing_pid = already_running()
    if existing_pid:
        print(f"Вже запущено (PID {existing_pid}) — відкриваю у браузері.")
        webbrowser.open(f"http://{HOST}:{PORT}")
        return

    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))

    server = ThreadingHTTPServer((HOST, PORT), Handler)

    def shutdown(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)

    url = f"http://{HOST}:{PORT}"
    print(f"YouTube Downloader запущено: {url}  (Ctrl+C або stop.sh для зупинки)")
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if os.path.isfile(PID_FILE):
            os.remove(PID_FILE)


if __name__ == "__main__":
    main()
