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
COOKIES_PATH = "/tmp/yt_cookies.txt"
MAX_AGE_SEC = 1800
os.makedirs(CACHE_DIR, exist_ok=True)

# אופציונלי: אם הוגדר משתנה סביבה YOUTUBE_COOKIES ב-Render, נשמור אותו כקובץ עוגיות ל-yt-dlp
if os.environ.get("YOUTUBE_COOKIES", "").strip():
    try:
        with open(COOKIES_PATH, "w", encoding="utf-8") as cf:
            cf.write(os.environ["YOUTUBE_COOKIES"].strip() + "\n")
    except Exception:
        pass

INVIDIOUS_INSTANCES = [
    "https://inv.nadeko.net",
    "https://yewtu.be",
    "https://invidious.nerdvpn.de",
    "https://iv.datura.network",
]

PIPED_INSTANCES = [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee",
]


def extract_yt_id(url_str):
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", url_str or "")
    return m.group(1) if m else ""


def find_cached_file(file_id):
    for ext in ("m4a", "mp3", "webm", "ogg", "opus"):
        p = os.path.join(CACHE_DIR, f"{file_id}.{ext}")
        if os.path.isfile(p) and os.path.getsize(p) > 8000:
            return p, f"{file_id}.{ext}"
    return None, None


def normalize_tokens(text):
    clean = re.sub(r"[^\w\u0590-\u05FF]+", " ", (text or "").lower())
    stop = {"של", "את", "השיר", "שיר", "שירים", "אלבום", "קליפ", "רשמי", "אודיו", "official", "audio", "video", "lyrics"}
    return [w for w in clean.split() if len(w) >= 2 and w not in stop]


def is_title_relevant(candidate_title, query_text):
    q_toks = normalize_tokens(query_text)
    if not q_toks:
        return True
    c_norm = " ".join(normalize_tokens(candidate_title))
    if not c_norm:
        return False
    hits = sum(1 for w in q_toks if w in c_norm)
    if len(q_toks) >= 3:
        return hits >= len(q_toks) - 1
    if len(q_toks) == 2:
        return hits >= 2
    return hits >= 1


def build_ytdlp_opts(out_tpl=None, player_clients=None, max_dur=900):
    opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 6,
        "retries": 1,
        "fragment_retries": 1,
        "source_address": "0.0.0.0",
        "geo_bypass": True,
        "match_filter": yt_dlp.utils.match_filter_func(f"duration <= {int(max_dur)}"),
    }
    if out_tpl:
        opts["outtmpl"] = out_tpl
    if player_clients:
        opts["extractor_args"] = {"youtube": {"player_client": player_clients}}
    if os.path.isfile(COOKIES_PATH):
        opts["cookiefile"] = COOKIES_PATH
    return opts


def ytdlp_download(target, out_tpl, player_clients=None, max_dur=900):
    opts = build_ytdlp_opts(out_tpl, player_clients, max_dur)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=True)
        if isinstance(info, dict) and "entries" in info and info["entries"]:
            info = info["entries"][0]
        return (info or {}).get("title") or "Track"


def ytdlp_search_soundcloud(query_text, out_tpl, max_dur=900):
    search_opts = build_ytdlp_opts(None, None, max_dur)
    search_opts["extract_flat"] = False
    with yt_dlp.YoutubeDL(search_opts) as ydl:
        info = ydl.extract_info(f"scsearch3:{query_text}", download=False)
    entries = (info or {}).get("entries") or []
    best = None
    best_score = -1
    q_toks = normalize_tokens(query_text)
    for ent in entries:
        if not isinstance(ent, dict):
            continue
        t = ent.get("title") or ""
        if not is_title_relevant(t, query_text):
            continue
        c_norm = " ".join(normalize_tokens(t))
        score = sum(1 for w in q_toks if w in c_norm)
        if score > best_score and (ent.get("webpage_url") or ent.get("url")):
            best_score = score
            best = ent
    if not best:
        return None
    target_url = best.get("webpage_url") or best.get("url")
    return ytdlp_download(target_url, out_tpl, None, max_dur)


def try_invidious_download(video_id, out_path_base, max_dur=900):
    if not video_id:
        return None, None, None
    for inst in INVIDIOUS_INSTANCES:
        try:
            req = urllib.request.Request(f"{inst}/api/v1/videos/{video_id}", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if int(data.get("lengthSeconds") or 0) > max_dur:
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
                    with urllib.request.urlopen(sreq, timeout=8) as sresp:
                        if sresp.status == 200:
                            raw = sresp.read()
                            if len(raw) > 12000:
                                with open(dest, "wb") as wf:
                                    wf.write(raw)
                                return dest, os.path.basename(dest), title
        except Exception:
            continue
    return None, None, None


def try_piped_download(video_id, out_path_base, max_dur=900):
    if not video_id:
        return None, None, None
    for inst in PIPED_INSTANCES:
        try:
            req = urllib.request.Request(f"{inst}/streams/{video_id}", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if int(data.get("duration") or 0) > max_dur:
                    return None, None, None
                title = data.get("title") or "Track"
                streams = [
                    s for s in (data.get("audioStreams") or [])
                    if s.get("url")
                ]
                streams.sort(key=lambda s: 0 if "mp4" in str(s.get("mimeType", "")) else 1)
                for st in streams[:2]:
                    mime = str(st.get("mimeType", ""))
                    ext = "m4a" if "mp4" in mime else "webm"
                    dest = f"{out_path_base}.{ext}"
                    sreq = urllib.request.Request(st["url"], headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(sreq, timeout=8) as sresp:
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
            try:
                max_dur = max(300, min(3600, int((qs.get("max_dur") or ["900"])[0])))
            except Exception:
                max_dur = 900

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

            errors = []
            title = query_text or "Track"
            yt_id = extract_yt_id(yt_url)

            # 1. ניסיון מהיר ביוטיוב דרך yt_dlp (IPv4 + לקוחות מרובים)
            if yt_url or query_text:
                target = yt_url if yt_url else f"ytsearch1:{query_text}"
                for clients in (["tv_embedded", "android_vr"], ["ios", "mweb"]):
                    try:
                        title = ytdlp_download(target, out_tpl, clients, max_dur)
                        saved_path, saved_fname = find_cached_file(file_id)
                        if saved_path:
                            return self._send_json(200, {
                                "ok": True,
                                "title": title,
                                "audioUrl": f"{proto}://{host}/file/{saved_fname}",
                                "fileName": saved_fname,
                                "source": "youtube"
                            })
                    except Exception as exc:
                        errors.append(f"yt({clients[0]}): {str(exc)[:110]}")

            # 2. גיבוי Piped + Invidious (אם יש מזהה יוטיוב)
            if yt_id:
                piped_path, piped_fname, piped_title = try_piped_download(yt_id, os.path.join(CACHE_DIR, file_id), max_dur)
                if piped_path:
                    return self._send_json(200, {
                        "ok": True,
                        "title": piped_title or title,
                        "audioUrl": f"{proto}://{host}/file/{piped_fname}",
                        "fileName": piped_fname,
                        "source": "piped"
                    })
                inv_path, inv_fname, inv_title = try_invidious_download(yt_id, os.path.join(CACHE_DIR, file_id), max_dur)
                if inv_path:
                    return self._send_json(200, {
                        "ok": True,
                        "title": inv_title or title,
                        "audioUrl": f"{proto}://{host}/file/{inv_fname}",
                        "fileName": inv_fname,
                        "source": "invidious"
                    })
                errors.append("piped+invidious: unavailable")

            # 3. גיבוי SoundCloud מדויק (בודק שהתוצאה תואמת לשיר המבוקש!)
            if query_text:
                try:
                    sc_title = ytdlp_search_soundcloud(query_text, out_tpl, max_dur)
                    if sc_title:
                        saved_path, saved_fname = find_cached_file(file_id)
                        if saved_path:
                            return self._send_json(200, {
                                "ok": True,
                                "title": sc_title,
                                "audioUrl": f"{proto}://{host}/file/{saved_fname}",
                                "fileName": saved_fname,
                                "source": "soundcloud"
                            })
                    errors.append("soundcloud: no matching track")
                except Exception as exc:
                    errors.append(f"soundcloud: {str(exc)[:110]}")

            return self._send_json(500, {
                "ok": False,
                "error": "download_failed",
                "detail": " | ".join(errors)[:400]
            })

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
