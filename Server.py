import hashlib
import json
import os
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
CACHE_DIR = "/tmp/music_cache"
MAX_AGE_SEC = 1800  # ניקוי אוטומטי של שירים ישנים אחרי 30 דקות
os.makedirs(CACHE_DIR, exist_ok=True)


def cleanup_old_files():
    while True:
        try:
            now = time.time()
            for name in os.listdir(CACHE_DIR):
                p = os.path.join(CACHE_DIR, name)
                if os.path.isfile(p) and (now - os.path.getmtime(p)) > MAX_AGE_SEC:
                    os.remove(p)
        except Exception:
            pass
        time.sleep(300)


class MusicHandler(BaseHTTPRequestHandler):
    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/health":
            return self._send_json(200, {"ok": True, "service": "yudash-music-extractor"})

        if path == "/extract":
            qs = urllib.parse.parse_qs(parsed.query)
            yt_url = (qs.get("url") or [""])[0].strip()
            if not yt_url:
                return self._send_json(400, {"ok": False, "error": "missing_url"})

            file_id = hashlib.md5(yt_url.encode("utf-8")).hexdigest()[:12]
            out_tpl = os.path.join(CACHE_DIR, f"{file_id}.%(ext)s")
            mp3_path = os.path.join(CACHE_DIR, f"{file_id}.mp3")
            host = self.headers.get("Host", f"localhost:{PORT}")
            proto = self.headers.get("X-Forwarded-Proto", "https" if "onrender" in host or "koyeb" in host or "hf.space" in host else "http")
            audio_url = f"{proto}://{host}/file/{file_id}.mp3"

            if os.path.isfile(mp3_path) and os.path.getsize(mp3_path) > 8000:
                return self._send_json(200, {"ok": True, "title": "Track", "audioUrl": audio_url})

            try:
                # הורדה והמרה ל-MP3 בקריאה אחת מהירה (עד 10 דקות אורך)
                dl_proc = subprocess.run(
                    [
                        "yt-dlp",
                        "--no-playlist",
                        "--no-warnings",
                        "--socket-timeout", "15",
                        "--extractor-args", "youtube:player_client=android,web",
                        "--match-filter", "duration <= 600",
                        "--no-simulate",
                        "--print", "%(title)s",
                        "-x", "--audio-format", "mp3", "--audio-quality", "5",
                        "-o", out_tpl,
                        yt_url,
                    ],
                    capture_output=True, text=True, timeout=60
                )
                if dl_proc.returncode != 0 or not os.path.isfile(mp3_path):
                    return self._send_json(500, {"ok": False, "error": "download_failed"})

                lines = [ln.strip() for ln in (dl_proc.stdout or "").splitlines() if ln.strip()]
                title = lines[0] if lines else "Track"
                return self._send_json(200, {"ok": True, "title": title, "audioUrl": audio_url})
            except Exception as exc:
                return self._send_json(500, {"ok": False, "error": str(exc)})

        if path.startswith("/file/"):
            fname = os.path.basename(path)
            if not fname.endswith(".mp3"):
                return self._send_json(400, {"ok": False, "error": "invalid_file"})
            fpath = os.path.join(CACHE_DIR, fname)
            if not os.path.isfile(fpath):
                return self._send_json(404, {"ok": False, "error": "not_found"})

            size = os.path.getsize(fpath)
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(fpath, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        return self._send_json(404, {"ok": False, "error": "unknown_route"})


if __name__ == "__main__":
    threading.Thread(target=cleanup_old_files, daemon=True).start()
    print(f"Yudash Music Extractor listening on 0.0.0.0:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), MusicHandler).serve_forever()