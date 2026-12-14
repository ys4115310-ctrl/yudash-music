import hashlib
import json
import os
import re
import urllib.request
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
CACHE_DIR = "/tmp/music_cache"
MAX_AGE_SEC = 1800  # ניקוי אוטומטי של שירים ישנים אחרי 30 דקות
os.makedirs(CACHE_DIR, exist_ok=True)



INVIDIOUS_INSTANCES = [
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://invidious.jing.rocks",
    "https://yewtu.be"
]

def extract_yt_id(url_str):
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", url_str or "")
    return m.group(1) if m else ""

def try_invidious_download(video_id, out_path_base):
    if not video_id:
        return None, None, None
    for inst in INVIDIOUS_INSTANCES:
        try:
            req = urllib.request.Request(
                f"{inst}/api/v1/videos/{video_id}",
                headers={"User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                length_sec = int(data.get("lengthSeconds") or 0)
                if length_sec > 600:
                    return None, None, None
                title = data.get("title") or "Track"
                streams = [
                    s for s in (data.get("adaptiveFormats") or [])
                    if str(s.get("type", "")).startswith("audio/") and s.get("url")
                ]
                streams.sort(key=lambda s: 0 if "mp4" in str(s.get("type", "")) else 1)
                for st in streams[:2]:
                    ext = "m4a" if "mp4" in str(st.get("type", "")) else "webm"
                    dest = f"{out_path_base}.{ext}"
                    sreq = urllib.request.Request(st["url"], headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(sreq, timeout=12) as sresp:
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

            def find_cached_file():
                for ext in ("m4a", "mp3", "webm", "ogg", "opus"):
                    p = os.path.join(CACHE_DIR, f"{file_id}.{ext}")
                    if os.path.isfile(p) and os.path.getsize(p) > 8000:
                        return p, f"{file_id}.{ext}"
                return None, None

            cached_path, cached_fname = find_cached_file()
            if cached_path:
                return self._send_json(200, {
                    "ok": True,
                    "title": query_text or "Track",
                    "audioUrl": f"{proto}://{host}/file/{cached_fname}",
                    "fileName": cached_fname
                })

            def run_ytdlp(target, extra_args=None, timeout_sec=14):
                cmd = [
                    "yt-dlp",
                    "--no-playlist",
                    "--no-warnings",
                    "--socket-timeout", "8",
                    "--match-filter", "duration <= 600",
                    "-f", "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio",
                    "--no-simulate",
                    "--print", "%(title)s",
                    "-o", out_tpl,
                ]
                if extra_args:
                    cmd.extend(extra_args)
                cmd.append(target)
                return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)

            try:
                dl_proc = None
                source = "youtube"
                target_url = yt_url if yt_url else f"ytsearch1:{query_text}"
                try:
                    dl_proc = run_ytdlp(target_url, ["--extractor-args", "youtube:player_client=android_vr,tv,ios"], timeout_sec=14)
                except subprocess.TimeoutExpired:
                    dl_proc = None

                saved_path, saved_fname = find_cached_file()

                # גיבוי דרך Invidious לשירים מלאים אם yt-dlp נחסם בשרת ענן
                if not saved_path and yt_url:
                    vid = extract_yt_id(yt_url)
                    inv_path, inv_fname, inv_title = try_invidious_download(vid, os.path.join(CACHE_DIR, file_id))
                    if inv_path:
                        saved_path, saved_fname = inv_path, inv_fname
                        source = "invidious"
                        return self._send_json(200, {
                            "ok": True,
                            "title": inv_title or query_text or "Track",
                            "audioUrl": f"{proto}://{host}/file/{saved_fname}",
                            "fileName": saved_fname,
                            "source": source
                        })

                # גיבוי מהיר ל-SoundCloud אם יוטיוב חסם בשרת ענן
                if not saved_path and query_text:
                    source = "soundcloud"
                    try:
                        sc_proc = run_ytdlp(f"scsearch1:{query_text}", timeout_sec=12)
                    except subprocess.TimeoutExpired:
                        sc_proc = None
                    saved_path, saved_fname = find_cached_file()
                    if saved_path and sc_proc:
                        sc_lines = [ln.strip() for ln in (sc_proc.stdout or "").splitlines() if ln.strip()]
                        sc_title = sc_lines[0] if sc_lines else ""
                        q_words = [w for w in query_text.split() if len(w) >= 2]
                        if q_words and not any(w in sc_title for w in q_words):
                            try:
                                os.remove(saved_path)
                            except Exception:
                                pass
                            saved_path, saved_fname = None, None
                        else:
                            dl_proc = sc_proc

                if not saved_path:
                    err_msg = (dl_proc.stderr or "")[:220] if dl_proc else "timeout"
                    return self._send_json(500, {"ok": False, "error": "download_failed", "detail": err_msg})

                lines = [ln.strip() for ln in (dl_proc.stdout or "").splitlines() if ln.strip()] if dl_proc else []
                title = lines[0] if lines else (query_text or "Track")
                return self._send_json(200, {
                    "ok": True,
                    "title": title,
                    "audioUrl": f"{proto}://{host}/file/{saved_fname}",
                    "fileName": saved_fname,
                    "source": source
                })
            except Exception as exc:
                return self._send_json(500, {"ok": False, "error": str(exc)})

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
