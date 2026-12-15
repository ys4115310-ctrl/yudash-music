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

HAS_COOKIES = False
if os.environ.get("YOUTUBE_COOKIES", "").strip():
    try:
        raw_ck = os.environ["YOUTUBE_COOKIES"].strip().replace("\\n", "\n")
        with open(COOKIES_PATH, "w", encoding="utf-8") as cf:
            cf.write(raw_ck + "\n")
        HAS_COOKIES = os.path.isfile(COOKIES_PATH) and os.path.getsize(COOKIES_PATH) > 20
    except Exception:
        HAS_COOKIES = False

STATIC_INVIDIOUS = [
    "https://inv.nadeko.net",
    "https://yewtu.be",
    "https://invidious.nerdvpn.de",
    "https://iv.datura.network",
]

PIPED_INSTANCES = [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee",
    "https://pipedapi.tokhmi.xyz",
]

_DYNAMIC_CACHE = {
    "cobalt": {"ts": 0, "list": []},
    "invidious": {"ts": 0, "list": []},
}


def extract_yt_id(url_str):
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", url_str or "")
    return m.group(1) if m else ""


def find_cached_file(file_id):
    for ext in ("mp3", "m4a", "webm", "ogg", "opus"):
        p = os.path.join(CACHE_DIR, f"{file_id}.{ext}")
        if os.path.isfile(p) and os.path.getsize(p) > 8000:
            return p, f"{file_id}.{ext}"
    return None, None


def normalize_hebrew_word(w):
    w = w.replace("יי", "י").replace("וו", "ו")
    for a, b in (("ם", "מ"), ("ן", "נ"), ("ץ", "צ"), ("ף", "פ"), ("ך", "כ")):
        w = w.replace(a, b)
    return w


def normalize_tokens(text):
    clean = re.sub(r"[^\w\u0590-\u05FF]+", " ", (text or "").lower())
    stop = {"של", "את", "השיר", "שיר", "שירים", "אלבום", "קליפ", "רשמי", "אודיו", "מילים", "official", "audio", "video", "lyrics"}
    return [normalize_hebrew_word(w) for w in clean.split() if len(w) >= 2 and w not in stop]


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


def get_cobalt_instances():
    now = time.time()
    if now - _DYNAMIC_CACHE["cobalt"]["ts"] < 900 and _DYNAMIC_CACHE["cobalt"]["list"]:
        return _DYNAMIC_CACHE["cobalt"]["list"]
    found = []
    try:
        req = urllib.request.Request("https://instances.cobalt.best/api/instances.json", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status == 200:
                arr = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if isinstance(arr, list):
                    for item in arr:
                        if not isinstance(item, dict):
                            continue
                        api_url = str(item.get("api") or "").strip().rstrip("/")
                        if not api_url:
                            continue
                        if not api_url.startswith("http"):
                            api_url = "https://" + api_url
                        if item.get("online") and item.get("services", {}).get("youtube", True):
                            if not item.get("info", {}).get("auth") and not item.get("turnstile"):
                                found.append(api_url)
    except Exception:
        pass
    if found:
        _DYNAMIC_CACHE["cobalt"] = {"ts": now, "list": found[:8]}
    return _DYNAMIC_CACHE["cobalt"]["list"]


def get_invidious_instances():
    now = time.time()
    if now - _DYNAMIC_CACHE["invidious"]["ts"] < 900 and _DYNAMIC_CACHE["invidious"]["list"]:
        return _DYNAMIC_CACHE["invidious"]["list"]
    found = list(STATIC_INVIDIOUS)
    try:
        req = urllib.request.Request("https://api.invidious.io/instances.json?sort_by=health", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status == 200:
                arr = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if isinstance(arr, list):
                    for entry in arr:
                        if not isinstance(entry, list) or len(entry) < 2:
                            continue
                        meta = entry[1] if isinstance(entry[1], dict) else {}
                        if meta.get("type") == "https" and meta.get("api") and meta.get("uri"):
                            uri = str(meta["uri"]).rstrip("/")
                            if uri not in found:
                                found.append(uri)
    except Exception:
        pass
    _DYNAMIC_CACHE["invidious"] = {"ts": now, "list": found[:10]}
    return _DYNAMIC_CACHE["invidious"]["list"]


def try_cobalt_download(yt_url, out_path_base, fallback_title="Track"):
    if not yt_url:
        return None, None, None
    instances = get_cobalt_instances()
    for inst in instances[:4]:
        try:
            payload = json.dumps({
                "url": yt_url,
                "downloadMode": "audio",
                "audioFormat": "mp3",
                "filenameStyle": "basic",
            }).encode("utf-8")
            req = urllib.request.Request(
                inst,
                data=payload,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=4) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                dl_url = data.get("url")
                if not dl_url:
                    continue
                dest = f"{out_path_base}.mp3"
                sreq = urllib.request.Request(dl_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(sreq, timeout=9) as sresp:
                    if sresp.status == 200:
                        raw = sresp.read()
                        if len(raw) > 12000 and not raw[:1].isin((b"{", b"<")) if hasattr(raw[:1], "isin") else (len(raw) > 12000 and raw[0:1] not in (b"{", b"<")):
                            with open(dest, "wb") as wf:
                                wf.write(raw)
                            return dest, os.path.basename(dest), fallback_title
        except Exception:
            continue
    return None, None, None


def build_ytdlp_opts(out_tpl=None, player_clients=None, max_dur=900):
    opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 5,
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
    if HAS_COOKIES and os.path.isfile(COOKIES_PATH):
        opts["cookiefile"] = COOKIES_PATH
    return opts


def ytdlp_download(target, out_tpl, player_clients=None, max_dur=900):
    opts = build_ytdlp_opts(out_tpl, player_clients, max_dur)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=True)
        if isinstance(info, dict) and "entries" in info and info["entries"]:
            info = info["entries"][0]
        return (info or {}).get("title") or "Track"


def ytdlp_search_and_download(search_prefix, query_text, out_tpl, player_clients=None, max_dur=900, exclude_id=""):
    search_opts = build_ytdlp_opts(None, player_clients, max_dur)
    search_opts["extract_flat"] = True
    with yt_dlp.YoutubeDL(search_opts) as ydl:
        info = ydl.extract_info(f"{search_prefix}:{query_text}", download=False)
    entries = (info or {}).get("entries") or []
    best = None
    best_score = -1
    q_toks = normalize_tokens(query_text)
    for ent in entries:
        if not isinstance(ent, dict):
            continue
        ent_id = ent.get("id") or ""
        if exclude_id and ent_id == exclude_id:
            continue
        t = ent.get("title") or ""
        if not is_title_relevant(t, query_text):
            continue
        c_norm = " ".join(normalize_tokens(t))
        score = sum(1 for w in q_toks if w in c_norm)
        target_u = ent.get("webpage_url") or ent.get("url") or (f"https://www.youtube.com/watch?v={ent_id}" if ent_id else "")
        if score > best_score and target_u:
            best_score = score
            best = target_u
    if not best:
        return None
    return ytdlp_download(best, out_tpl, player_clients, max_dur)


def try_audius_download(query_text, out_path_base, max_dur=900):
    if not query_text:
        return None, None, None
    try:
        q_enc = urllib.parse.quote(query_text)
        req = urllib.request.Request(
            f"https://discoveryprovider.audius.co/v1/tracks/search?query={q_enc}&app_name=yudash",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status != 200:
                return None, None, None
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        for tr in (data.get("data") or [])[:5]:
            title = tr.get("title") or ""
            artist = (tr.get("user") or {}).get("name") or ""
            full_title = f"{artist} - {title}".strip(" -")
            dur = int(tr.get("duration") or 0)
            if dur > max_dur or not tr.get("id"):
                continue
            if not is_title_relevant(full_title, query_text):
                continue
            dest = f"{out_path_base}.mp3"
            sreq = urllib.request.Request(
                f"https://discoveryprovider.audius.co/v1/tracks/{tr['id']}/stream?app_name=yudash",
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(sreq, timeout=8) as sresp:
                if sresp.status == 200:
                    raw = sresp.read()
                    if len(raw) > 12000:
                        with open(dest, "wb") as wf:
                            wf.write(raw)
                        return dest, os.path.basename(dest), full_title
    except Exception:
        pass
    return None, None, None


def try_invidious_download(video_id, out_path_base, max_dur=900):
    if not video_id:
        return None, None, None
    for inst in get_invidious_instances()[:5]:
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
            return self._send_json(200, {"ok": True, "service": "yudash-music-extractor", "cookies": HAS_COOKIES})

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
                for clients in (["tv_embedded", "android_vr"], ["android_sdkless", "ios"], ["mweb"]):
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
                        err_s = str(exc)
                        if not yt_id:
                            m_id = re.search(r"\[youtube\]\s*([A-Za-z0-9_-]{11})", err_s)
                            if m_id:
                                yt_id = m_id.group(1)
                                yt_url = f"https://www.youtube.com/watch?v={yt_id}"
                        errors.append(f"yt({clients[0]}): {err_s[:90]}")
                        if "not a bot" in err_s.lower() and not HAS_COOKIES:
                            break

            # 2. גיבוי Cobalt ציבורי (עוקף חסימות IP של יוטיוב בלי עוגיות!)
            if yt_url:
                cob_path, cob_fname, cob_title = try_cobalt_download(yt_url, os.path.join(CACHE_DIR, file_id), title)
                if cob_path:
                    return self._send_json(200, {
                        "ok": True,
                        "title": cob_title,
                        "audioUrl": f"{proto}://{host}/file/{cob_fname}",
                        "fileName": cob_fname,
                        "source": "cobalt"
                    })
                errors.append("cobalt: unavailable")

            # 3. גיבוי Piped + Invidious דינמי (אם יש מזהה יוטיוב)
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

            # 4. גיבוי Audius (שירים מלאים בחינם ללא חסימות)
            if query_text:
                aud_path, aud_fname, aud_title = try_audius_download(query_text, os.path.join(CACHE_DIR, file_id), max_dur)
                if aud_path:
                    return self._send_json(200, {
                        "ok": True,
                        "title": aud_title,
                        "audioUrl": f"{proto}://{host}/file/{aud_fname}",
                        "fileName": aud_fname,
                        "source": "audius"
                    })

            # 5. גיבוי SoundCloud מדויק (בודק שהתוצאה תואמת לשיר המבוקש!)
            if query_text:
                try:
                    sc_title = ytdlp_search_and_download("scsearch5", query_text, out_tpl, None, max_dur)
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
                    errors.append(f"soundcloud: {str(exc)[:90]}")

            return self._send_json(500, {
                "ok": False,
                "error": "download_failed",
                "detail": " | ".join(errors)[:450]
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
