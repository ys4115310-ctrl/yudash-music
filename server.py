import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import yt_dlp

PORT = int(os.environ.get("PORT", "8080"))
CACHE_DIR = "/tmp/music_cache"
MAX_AGE_SEC = 1800
os.makedirs(CACHE_DIR, exist_ok=True)

INVIDIOUS_INSTANCES = ["https://inv.nadeko.net", "https://yewtu.be"]


def extract_yt_id(url_str):
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", url_str or "")
    return m.group(1) if m else ""


def find_cached_file(file_id):
    for ext in ("m4a", "mp3", "webm", "ogg", "opus"):
        p = os.path.join(CACHE_DIR, f"{file_id}.{ext}")
        if os.path.isfile(p) and os.path.getsize(p) > 8000:
            return p, f"{file_id}.{ext}"
    return None, None


def ytdlp_download(target, out_tpl, player_clients=None):
    opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio",
        "outtmpl": out_tpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 8,
        "match_filter": yt_dlp.utils.match_filter_func("duration <= 600"),
    }
    if player_clients:
        opts["extractor_args"] = {"youtube": {"player_client": player_clients}}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=True)
        if isinstance(info, dict) and "entries" in info and info["entries"]:
            info = info["entries"][0]
        return (info or {}).get("title") or "Track"


def try_invidious_download(video_id, out_path_base):
    if not video_id:
        return None, None, None
    for inst in INVIDIOUS_INSTANCES:
        try:
            req = urllib.request.Request(f"{inst}/api/v1/videos/{video_id}", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if int(data.get("lengthSeconds") or 0) > 600:
                    return None, None, None
                title = data.get("title") or "Track"
                streams = [
                    s for s in (data.get("adaptiveFormats") or [])
                    if str(s.get("type", "")).startswith("audio/") and s.get("url")
                ]
                streams.sort(key=lambda s: 0 if "mp4" in str(s.get("type", "")) else 1)
                for st in streams[:1]:
                    ext = "m4a" if "mp4" in str(st.get("type", "")) else "webm"
                    dest = f"{out_path_base}.{ext}"
                    sreq = urllib.request.Request(st["url"], headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(sreq, timeout=10) as sresp:
                        if sresp.status == 200:
                            raw = sresp.read()
                            if len(raw) > 12000:
                                with open(dest, "wb") as wf:
                                    wf.write(raw)
                                return dest, os.path.basename(dest), title
        except Exception:
            continue
    return None, None, None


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
            query_text = (qs.get("q") or [""])[0].strip()
            if not yt_url and not query_text:
                return self._send_json(400, {"ok": False, "error": "missing_url"})

            cache_key = yt_url or f"q:{query_text}"
            file_id = hashlib.md5(cache_key.encode("utf-8")).hexdigest()[:12]
            out_tpl = os.path.join(CACHE_DIR, f"{file_id}.%(ext)s")
            host = self.headers.get("Host", f"localhost:{PORT}")
            proto = self.headers.get("X-Forwarded-Proto", "https" if "onrender" in host or "koyeb" in host or "hf.space" in host else "http")

            cached_path, cached_fname = find_cached_file(file_id)
            if cached_path:
                return self._send_json(200, {
                    "ok": True,
                    "title": query_text or "Track",
                    "audioUrl": f"{proto}://{host}/file/{cached_fname}",
                    "fileName": cached_fname
                })

            last_err = ""
            title = query_text or "Track"
            source = "youtube"

            # 1. ניסיון מהיר ביוטיוב דרך yt_dlp ישירות בזיכרון
            target = yt_url if yt_url else f"ytsearch1:{query_text}"
            for clients in (["android_vr", "tv"], ["ios", "mweb"]):
                try:
                    title = ytdlp_download(target, out_tpl, clients)
                    saved_path, saved_fname = find_cached_file(file_id)
                    if saved_path:
                        return self._send_json(200, {
                            "ok": True,
                            "title": title,
                            "audioUrl": f"{proto}://{host}/file/{saved_fname}",
                            "fileName": saved_fname,
                            "source": source
                        })
                except Exception as exc:
                    last_err = str(exc)[:220]

            # 2. גיבוי Invidious (אם יש URL יוטיוב)
            if yt_url:
                inv_path, inv_fname, inv_title = try_invidious_download(extract_yt_id(yt_url), os.path.join(CACHE_DIR, file_id))
                if inv_path:
                    return self._send_json(200, {
                        "ok": True,
                        "title": inv_title or title,
                        "audioUrl": f"{proto}://{host}/file/{inv_fname}",
                        "fileName": inv_fname,
                        "source": "invidious"
                    })

            # 3. גיבוי SoundCloud לשירים מלאים
            if query_text:
                try:
                    sc_title = ytdlp_download(f"scsearch1:{query_text}", out_tpl, None)
                    saved_path, saved_fname = find_cached_file(file_id)
                    if saved_path:
                        return self._send_json(200, {
                            "ok": True,
                            "title": sc_title or title,
                            "audioUrl": f"{proto}://{host}/file/{saved_fname}",
                            "fileName": saved_fname,
                            "source": "soundcloud"
                        })
                except Exception as exc:
                    last_err = str(exc)[:220]

            return self._send_json(500, {"ok": False, "error": "download_failed", "detail": last_err})

        if path.startswith("/file/"):
            fname = os.path.basename(path)
            if not any(fname.endswith(ext) for ext in (".mp3", ".m4a", ".webm", ".ogg", ".opus")):
                return self._send_json(400, {"ok": False, "error": "invalid_file"})
            fpath = os.path.join(CACHE_DIR, fname)
            if not os.path.isfile(fpath):
                return self._send_json(404, {"ok": False, "error": "not_found"})

            ctype = "audio/mp4" if fname.endswith(".m4a") else ("audio/mpeg" if fname.endswith(".mp3") else "application/octet-stream")
            size = os.path.getsize(fpath)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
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
