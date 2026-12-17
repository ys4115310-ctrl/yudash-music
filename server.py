import concurrent.futures
import gc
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
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
RAPIDAPI_KEY = os.environ.get("RAPIDAPI_KEY", "").strip()
RAPIDAPI_HOST = os.environ.get("RAPIDAPI_HOST", "youtube-mp36.p.rapidapi.com").strip()
APIFY_TOKENS = [t.strip() for t in os.environ.get("APIFY_TOKEN", "").split(",") if t.strip()]
APIFY_ACTOR = os.environ.get("APIFY_ACTOR", "t2solutions~youtube-mp3-downloader").strip()
_APIFY_LOCK = threading.Lock()
_APIFY_JOBS = {}
_APIFY_SEM = threading.Semaphore(2)
_EXTRACT_DEDUPE_LOCK = threading.Lock()
_EXTRACT_INFLIGHT = {}
CACHE_DIR = "/tmp/music_cache"
COOKIES_PATH = "/tmp/yt_cookies.txt"
MAX_AGE_SEC = 180
MAX_CACHE_BYTES = 40 * 1024 * 1024
os.makedirs(CACHE_DIR, exist_ok=True)

HAS_COOKIES = False
COOKIES_LINE_COUNT = 0

HAS_AUTH_COOKIE = False

def normalize_netscape_cookies(raw_text):
    text = (raw_text or "").strip().replace("\r\n", "\n").replace("\\n", "\n").replace("\\t", "\t")
    # אם Render שיטח ירידות שורה לרווחים, מפרידים לפני דומיינים (כולל #HttpOnly_)
    if "\n" not in text and (".youtube.com" in text or ".google.com" in text):
        text = re.sub(r"\s+(?=(?:#HttpOnly_)?\.(?:youtube|google)\.com\b)", "\n", text)
    lines = ["# Netscape HTTP Cookie File"]
    valid = 0
    has_auth = False
    for line in text.splitlines():
        s = line.strip()
        if not s or (s.startswith("#") and not s.startswith("#HttpOnly_")):
            continue
        parts = s.split("\t") if "\t" in s else re.split(r"\s+", s, maxsplit=6)
        if len(parts) >= 7:
            if parts[5] in ("SID", "HSID", "SSID", "LOGIN_INFO", "__Secure-1PSID", "__Secure-3PSID"):
                has_auth = True
            lines.append("\t".join(parts[:7]))
            valid += 1
    return "\n".join(lines) + "\n", valid, has_auth

if os.environ.get("YOUTUBE_COOKIES", "").strip():
    try:
        norm_ck, COOKIES_LINE_COUNT, HAS_AUTH_COOKIE = normalize_netscape_cookies(os.environ["YOUTUBE_COOKIES"])
        if COOKIES_LINE_COUNT > 0:
            with open(COOKIES_PATH, "w", encoding="utf-8") as cf:
                cf.write(norm_ck)
            HAS_COOKIES = True
    except Exception:
        HAS_COOKIES = False
        COOKIES_LINE_COUNT = 0

STATIC_INVIDIOUS = [
    "https://inv.nadeko.net",
    "https://yewtu.be",
    "https://invidious.nerdvpn.de",
]

PIPED_INSTANCES = [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee",
]

_DYNAMIC_CACHE = {
    "cobalt": {"ts": 0, "list": []},
    "invidious": {"ts": 0, "list": list(STATIC_INVIDIOUS)},
}


def _stream_to_file(req_or_url, dest_path, timeout_sec=8):
    req = req_or_url if isinstance(req_or_url, urllib.request.Request) else urllib.request.Request(req_or_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout_sec) as sresp:
        if sresp.status != 200:
            return False, f"http_{sresp.status}"
        first = sresp.read(16384)
        if not first or first[0:1] in (b"{", b"<"):
            return False, "invalid_payload"
        total = len(first)
        with open(dest_path, "wb") as wf:
            wf.write(first)
            while True:
                chunk = sresp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > 25 * 1024 * 1024:
                    break
                wf.write(chunk)
        if total < 12000:
            try:
                os.remove(dest_path)
            except Exception:
                pass
            return False, f"too_small({total})"
        return True, ""


def _trim_cache_dir():
    try:
        now = time.time()
        entries = []
        total_sz = 0
        for name in os.listdir(CACHE_DIR):
            p = os.path.join(CACHE_DIR, name)
            if not os.path.isfile(p):
                continue
            st = os.stat(p)
            if (now - st.st_mtime) > MAX_AGE_SEC:
                os.remove(p)
            else:
                entries.append((st.st_mtime, st.st_size, p))
                total_sz += st.st_size
        if total_sz > MAX_CACHE_BYTES:
            entries.sort(key=lambda x: x[0])
            for _, sz, p in entries:
                if total_sz <= MAX_CACHE_BYTES:
                    break
                try:
                    os.remove(p)
                    total_sz -= sz
                except Exception:
                    pass
    except Exception:
        pass


def extract_yt_id(url_str):
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", url_str or "")
    return m.group(1) if m else ""


def find_cached_file(file_id):
    for ext in ("mp3", "m4a", "webm", "ogg", "opus", "mp4"):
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


def refresh_dynamic_instances():
    now = time.time()
    if now - _DYNAMIC_CACHE["cobalt"]["ts"] >= 600:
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
        _DYNAMIC_CACHE["cobalt"] = {"ts": now, "list": found[:6]}

    if now - _DYNAMIC_CACHE["invidious"]["ts"] >= 600:
        found_inv = list(STATIC_INVIDIOUS)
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
                                if uri not in found_inv:
                                    found_inv.append(uri)
        except Exception:
            pass
        _DYNAMIC_CACHE["invidious"] = {"ts": now, "list": found_inv[:6]}


def try_single_cobalt(inst, yt_url, out_path_base, fallback_title):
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
            headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            dl_url = data.get("url")
            if not dl_url:
                return None
            dest = f"{out_path_base}.mp3"
            sreq = urllib.request.Request(dl_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(sreq, timeout=6) as sresp:
                if sresp.status == 200:
                    raw = sresp.read()
                    if len(raw) > 12000 and raw[0:1] not in (b"{", b"<"):
                        with open(dest, "wb") as wf:
                            wf.write(raw)
                        return dest, os.path.basename(dest), fallback_title, "cobalt"
    except Exception:
        pass
    return None


def try_single_piped(inst, video_id, out_path_base, max_dur):
    try:
        req = urllib.request.Request(f"{inst}/streams/{video_id}", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if int(data.get("duration") or 0) > max_dur:
                return None
            title = data.get("title") or "Track"
            streams = [s for s in (data.get("audioStreams") or []) if s.get("url")]
            streams.sort(key=lambda s: 0 if "mp4" in str(s.get("mimeType", "")) else 1)
            for st in streams[:1]:
                mime = str(st.get("mimeType", ""))
                ext = "m4a" if "mp4" in mime else "webm"
                dest = f"{out_path_base}.{ext}"
                sreq = urllib.request.Request(st["url"], headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(sreq, timeout=6) as sresp:
                    if sresp.status == 200:
                        raw = sresp.read()
                        if len(raw) > 12000:
                            with open(dest, "wb") as wf:
                                wf.write(raw)
                            return dest, os.path.basename(dest), title, "piped"
    except Exception:
        pass
    return None


def try_single_invidious(inst, video_id, out_path_base, max_dur):
    try:
        req = urllib.request.Request(f"{inst}/api/v1/videos/{video_id}", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if int(data.get("lengthSeconds") or 0) > max_dur:
                return None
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
                with urllib.request.urlopen(sreq, timeout=6) as sresp:
                    if sresp.status == 200:
                        raw = sresp.read()
                        if len(raw) > 12000:
                            with open(dest, "wb") as wf:
                                wf.write(raw)
                            return dest, os.path.basename(dest), title, "invidious"
    except Exception:
        pass
    return None


def race_yt_fallbacks(yt_url, yt_id, out_path_base, fallback_title, max_dur, timeout_sec=6.5):
    if not _DYNAMIC_CACHE["cobalt"]["list"]:
        refresh_dynamic_instances()

    tasks = []
    cobalt_list = _DYNAMIC_CACHE["cobalt"]["list"][:3]
    inv_list = _DYNAMIC_CACHE["invidious"]["list"][:3]

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        if yt_url:
            for inst in cobalt_list:
                tasks.append(pool.submit(try_single_cobalt, inst, yt_url, out_path_base, fallback_title))
        if yt_id:
            for inst in PIPED_INSTANCES[:3]:
                tasks.append(pool.submit(try_single_piped, inst, yt_id, out_path_base, max_dur))
            for inst in inv_list:
                tasks.append(pool.submit(try_single_invidious, inst, yt_id, out_path_base, max_dur))

        if not tasks:
            return None

        deadline = time.time() + timeout_sec
        for fut in concurrent.futures.as_completed(tasks, timeout=timeout_sec):
            try:
                res = fut.result()
                if res:
                    return res
            except Exception:
                pass
            if time.time() >= deadline:
                break
    return None


def build_ytdlp_opts(out_tpl=None, player_clients=None, max_dur=900):
    is_safari = bool(player_clients and "web_safari" in player_clients)
    opts = {
        "format": "ba/b" if not is_safari else "b/ba",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 5,
        "retries": 1,
        "fragment_retries": 1,
        "source_address": "0.0.0.0",
        "geo_bypass": True,
        "remote_components": ["ejs:github"],
        "match_filter": yt_dlp.utils.match_filter_func(f"duration <= {int(max_dur)}"),
    }
    if is_safari and out_tpl:
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "128"}]
    if out_tpl:
        opts["outtmpl"] = out_tpl
    if player_clients:
        opts["extractor_args"] = {"youtube": {"player_client": player_clients}}
    if HAS_COOKIES and os.path.isfile(COOKIES_PATH):
        opts["cookiefile"] = COOKIES_PATH
    if PROXY_URL:
        opts["proxy"] = PROXY_URL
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


def _find_first_http_url(obj):
    if isinstance(obj, str):
        s = obj.strip()
        if s.startswith("http://") or s.startswith("https://"):
            netloc = urllib.parse.urlparse(s).netloc.lower()
            if "youtube.com" not in netloc and "youtu.be" not in netloc:
                return s
    elif isinstance(obj, dict):
        for k in ("mp3_url", "link", "url", "dlink", "downloadUrl", "dl", "audio", "file", "mp3"):
            if k in obj:
                u = _find_first_http_url(obj[k])
                if u:
                    return u
        for v in obj.values():
            u = _find_first_http_url(v)
            if u:
                return u
    elif isinstance(obj, list):
        for v in obj:
            u = _find_first_http_url(v)
            if u:
                return u
    return ""


def _try_single_rapidapi_host(host_name, yt_id, full_yt, out_path_base, fallback_title="Track", max_dur=900):
    if "mp315" in host_name:
        api_url = f"https://{host_name}/?url={urllib.parse.quote(full_yt, safe='')}"
    elif "mp310" in host_name:
        api_url = f"https://{host_name}/download/mp3?url={urllib.parse.quote(full_yt, safe='')}"
    elif "mp3-download3" in host_name:
        api_url = f"https://{host_name}/downloads/convert_audio?url={urllib.parse.quote(full_yt, safe='')}&format=mp3"
    elif "youtube-info-download-api" in host_name:
        api_url = f"https://{host_name}/ajax/download.php?url={urllib.parse.quote(full_yt, safe='')}&format=mp3"
    else:
        api_url = f"https://{host_name}/dl?id={urllib.parse.quote(yt_id)}"
    last_err = "unknown"
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                api_url,
                headers={
                    "X-RapidAPI-Key": RAPIDAPI_KEY,
                    "X-RapidAPI-Host": host_name,
                    "User-Agent": "Mozilla/5.0",
                },
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw_json = resp.read().decode("utf-8", errors="ignore")
                try:
                    data = json.loads(raw_json)
                except Exception:
                    data = {"url": raw_json.strip()}

            # זרימה דו-שלבית עבור youtube-info-download-api (progress_url / /api/progress?id=... -> download_url)
            progress_url = str(data.get("progress_url") or "").strip()
            job_id = str(data.get("id") or "").strip()
            dl_url = str(data.get("download_url") or "").strip()
            if "youtube-info-download-api" in host_name and not progress_url and job_id and not dl_url:
                progress_url = f"https://{host_name}/api/progress?id={urllib.parse.quote(job_id)}"
            if progress_url and not dl_url:
                p_headers = {"User-Agent": "Mozilla/5.0"}
                if "rapidapi.com" in progress_url:
                    p_headers["X-RapidAPI-Key"] = RAPIDAPI_KEY
                    p_headers["X-RapidAPI-Host"] = host_name
                for _ in range(8):
                    time.sleep(0.9)
                    preq = urllib.request.Request(progress_url, headers=p_headers)
                    with urllib.request.urlopen(preq, timeout=5) as presp:
                        pdata = json.loads(presp.read().decode("utf-8", errors="ignore"))
                    dl_url = str(pdata.get("download_url") or "").strip()
                    if dl_url:
                        data = {**data, **pdata}
                        break
                    if str(pdata.get("text") or "").lower() == "error" or pdata.get("success") == -1:
                        return None, f"progress_err({str(pdata)[:80]})"
                if not dl_url:
                    return None, "progress_timeout"

            status = str(data.get("status") or "").lower()
            if status == "processing" and attempt == 0:
                time.sleep(1.2)
                continue
            if not dl_url:
                dl_url = _find_first_http_url(data)
            if not dl_url:
                last_err = f"no_url_in_json({raw_json[:100]})"
                return None, last_err
            dur = float(data.get("duration") or 0)
            if dur and dur > max_dur:
                return None, f"too_long({dur}s)"
            title = data.get("title") or (data.get("info") or {}).get("title") or fallback_title
            dest = f"{out_path_base}.mp3"
            ok_dl, dl_err = _stream_to_file(dl_url, dest, timeout_sec=8)
            if ok_dl:
                return (dest, os.path.basename(dest), title), ""
            last_err = f"audio_{dl_err}"
        except Exception as exc:
            last_err = str(exc)[:90]
            if attempt == 0 and any(code in last_err for code in ("502", "503", "504")):
                time.sleep(0.5)
                continue
            break
    return None, last_err


def try_rapidapi_download(yt_id, yt_url, out_path_base, fallback_title="Track", max_dur=900):
    if not RAPIDAPI_KEY or not yt_id:
        return None, "missing_key_or_id"
    full_yt = yt_url or f"https://www.youtube.com/watch?v={yt_id}"
    hosts = [h.strip() for h in RAPIDAPI_HOST.split(",") if h.strip()]
    errs = []
    for h in hosts:
        res, err = _try_single_rapidapi_host(h, yt_id, full_yt, out_path_base, fallback_title, max_dur)
        if res:
            return res, ""
        errs.append(f"{h}:{err}")
    return None, " ; ".join(errs)[:160]




def _run_apify_job(file_id, yt_id, full_yt, out_path_base, fallback_title, max_dur):
    with _APIFY_SEM:
        return _run_apify_job_inner(file_id, yt_id, full_yt, out_path_base, fallback_title, max_dur)


def _run_apify_job_inner(file_id, yt_id, full_yt, out_path_base, fallback_title, max_dur):
    dest = f"{out_path_base}.mp3"
    errs = []
    for idx, tok in enumerate(APIFY_TOKENS):
        try:
            start_url = f"https://api.apify.com/v2/actors/{APIFY_ACTOR}/runs?token={urllib.parse.quote(tok)}"
            payload = json.dumps({
                "urls": [full_yt],
                "format": "mp3",
                "bitrate": "128",
                "maxDurationMinutes": max(5, min(180, int(max_dur / 60) + 1))
            }).encode("utf-8")
            req = urllib.request.Request(
                start_url,
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                run_data = json.loads(resp.read().decode("utf-8", errors="ignore")).get("data") or {}
            run_id = run_data.get("id") or ""
            dataset_id = run_data.get("defaultDatasetId") or ""
            if not run_id or not dataset_id:
                errs.append(f"tok{idx+1}:missing_run_id")
                continue
            print(f"[APIFY] started run_id={run_id} yt_id={yt_id} tok={idx+1}/{len(APIFY_TOKENS)}", flush=True)

            deadline = time.time() + 115
            final_status = ""
            while time.time() < deadline:
                time.sleep(3.0)
                st_url = f"https://api.apify.com/v2/actor-runs/{run_id}?token={urllib.parse.quote(tok)}"
                with urllib.request.urlopen(urllib.request.Request(st_url, headers={"User-Agent": "Mozilla/5.0"}), timeout=10) as sresp:
                    st_data = json.loads(sresp.read().decode("utf-8", errors="ignore")).get("data") or {}
                final_status = str(st_data.get("status") or "").upper()
                if final_status in ("SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"):
                    break

            if final_status != "SUCCEEDED":
                errs.append(f"tok{idx+1}:status_{final_status or 'timeout'}")
                print(f"[APIFY] failed run_id={run_id} status={final_status}", flush=True)
                continue

            items_url = f"https://api.apify.com/v2/datasets/{dataset_id}/items?token={urllib.parse.quote(tok)}"
            with urllib.request.urlopen(urllib.request.Request(items_url, headers={"User-Agent": "Mozilla/5.0"}), timeout=15) as iresp:
                items = json.loads(iresp.read().decode("utf-8", errors="ignore"))
            if not isinstance(items, list) or not items:
                errs.append(f"tok{idx+1}:empty_dataset")
                continue
            item = items[0] if isinstance(items[0], dict) else {}
            dl_url = str(item.get("downloadUrl") or item.get("download_url") or item.get("url") or "").strip()
            if not dl_url or not dl_url.startswith("http"):
                errs.append(f"tok{idx+1}:no_dl_url({str(item)[:80]})")
                continue
            title = str(item.get("title") or fallback_title)
            ok_dl, dl_err = _stream_to_file(dl_url, dest, timeout_sec=25)
            if ok_dl:
                with _APIFY_LOCK:
                    _APIFY_JOBS[file_id] = {"status": "done", "title": title, "ts": time.time(), "error": ""}
                print(f"[APIFY] SUCCESS yt_id={yt_id} file={os.path.basename(dest)} title={title}", flush=True)
                gc.collect()
                return
            errs.append(f"tok{idx+1}:audio_{dl_err}")
        except Exception as exc:
            err_s = str(exc)[:100]
            errs.append(f"tok{idx+1}:{err_s}")
            print(f"[APIFY] error tok={idx+1} yt_id={yt_id} err={err_s}", flush=True)
    with _APIFY_LOCK:
        _APIFY_JOBS[file_id] = {"status": "failed", "title": fallback_title, "ts": time.time(), "error": " ; ".join(errs)[:250]}
    gc.collect()


def try_audius_download(query_text, out_path_base, max_dur=900):
    if not query_text:
        return None
    try:
        q_enc = urllib.parse.quote(query_text)
        req = urllib.request.Request(
            f"https://discoveryprovider.audius.co/v1/tracks/search?query={q_enc}&app_name=yudash",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            if resp.status != 200:
                return None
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
            with urllib.request.urlopen(sreq, timeout=5) as sresp:
                if sresp.status == 200:
                    raw = sresp.read()
                    if len(raw) > 12000:
                        with open(dest, "wb") as wf:
                            wf.write(raw)
                        return dest, os.path.basename(dest), full_title
    except Exception:
        pass
    return None


def background_maintenance():
    while True:
        try:
            refresh_dynamic_instances()
        except Exception:
            pass
        _trim_cache_dir()
        gc.collect()
        time.sleep(60)


class MusicHandler(BaseHTTPRequestHandler):
    def _send_json(self, code, payload):
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/health") or parsed.path.startswith("/file/"):
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg" if parsed.path.endswith(".mp3") else "application/json")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/health":
            return self._send_json(200, {
                "ok": True,
                "service": "yudash-music-extractor",
                "cookies": HAS_COOKIES,
                "cookiesLines": COOKIES_LINE_COUNT,
                "hasAuthCookie": HAS_AUTH_COOKIE,
                "cobaltCount": len(_DYNAMIC_CACHE["cobalt"]["list"]),
                "invidiousCount": len(_DYNAMIC_CACHE["invidious"]["list"]),
                "hasProxy": bool(PROXY_URL),
                "hasRapidApi": bool(RAPIDAPI_KEY),
                "hasApify": bool(APIFY_TOKENS),
                "apifyTokenCount": len(APIFY_TOKENS),
            })

        if path == "/extract":
            started = time.time()
            qs = urllib.parse.parse_qs(parsed.query)
            yt_url = (qs.get("url") or [""])[0].strip()
            query_text = (qs.get("q") or [""])[0].strip()
            self._allow_apify = (qs.get("no_apify") or ["0"])[0] != "1"
            try:
                max_dur = max(300, min(3600, int((qs.get("max_dur") or ["900"])[0])))
            except Exception:
                max_dur = 900

            if not yt_url and not query_text:
                return self._send_json(400, {"ok": False, "error": "missing_url"})

            yt_id_pre = extract_yt_id(yt_url)
            cache_key = f"yt:{yt_id_pre}" if yt_id_pre else (yt_url or f"q:{query_text}")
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
                    "fileName": cached_fname,
                    "source": "cache"
                })

            # מניעת הורדות כפולות במקביל לאותו שיר
            with _EXTRACT_DEDUPE_LOCK:
                inflight_ev = _EXTRACT_INFLIGHT.get(file_id)
                is_owner = inflight_ev is None
                if is_owner:
                    inflight_ev = threading.Event()
                    _EXTRACT_INFLIGHT[file_id] = inflight_ev
            if not is_owner:
                inflight_ev.wait(timeout=10.0)
                cached_path, cached_fname = find_cached_file(file_id)
                if cached_path:
                    return self._send_json(200, {
                        "ok": True,
                        "title": query_text or "Track",
                        "audioUrl": f"{proto}://{host}/file/{cached_fname}",
                        "fileName": cached_fname,
                        "source": "deduped_cache"
                    })
                return self._send_json(202, {
                    "ok": False,
                    "pending": True,
                    "status": "running",
                    "source": "deduped"
                })

            try:
                return self._handle_extract_inner(file_id, yt_url, query_text, max_dur, out_tpl, proto, host, started)
            finally:
                with _EXTRACT_DEDUPE_LOCK:
                    ev = _EXTRACT_INFLIGHT.pop(file_id, None)
                    if ev:
                        ev.set()

        if path == "/clear_cache":
            removed = 0
            try:
                for fn in os.listdir(CACHE_DIR):
                    p = os.path.join(CACHE_DIR, fn)
                    if os.path.isfile(p):
                        os.remove(p)
                        removed += 1
            except Exception:
                pass
            with _APIFY_LOCK:
                _APIFY_JOBS.clear()
            return self._send_json(200, {"ok": True, "removed": removed})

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
            try:
                with open(fpath, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        return self._send_json(404, {"ok": False, "error": "unknown_route"})

    def _handle_extract_inner(self, file_id, yt_url, query_text, max_dur, out_tpl, proto, host, started):
            errors = []
            title = query_text or "Track"
            yt_id = extract_yt_id(yt_url)

            _trim_cache_dir()

            # 0. Apify אסינכרוני (עובד אמין גם על IP של Render — מחזיר 202 עד שהקובץ מוכן ב-cache)
            if APIFY_TOKENS and yt_id and not os.environ.get('_NO_APIFY_FLAG') and getattr(self, '_allow_apify', True):
                full_yt_apify = yt_url or f"https://www.youtube.com/watch?v={yt_id}"
                with _APIFY_LOCK:
                    job = _APIFY_JOBS.get(file_id)
                    if job and job.get("status") == "failed" and (time.time() - job.get("ts", 0)) > 120:
                        job = None
                    if not job:
                        _APIFY_JOBS[file_id] = {"status": "running", "title": title, "ts": time.time(), "error": ""}
                        threading.Thread(
                            target=_run_apify_job,
                            args=(file_id, yt_id, full_yt_apify, os.path.join(CACHE_DIR, file_id), title, max_dur),
                            daemon=True,
                        ).start()
                        job = _APIFY_JOBS[file_id]
                if job.get("status") == "running" and (time.time() - job.get("ts", 0)) < 130:
                    return self._send_json(202, {
                        "ok": False,
                        "pending": True,
                        "status": "running",
                        "source": "apify",
                        "elapsedSec": int(time.time() - job.get("ts", 0)),
                    })
                if job.get("status") == "failed":
                    errors.append(f"apify: {job.get('error', 'failed')}")

            # 1. RapidAPI קודם (קל מאוד בזיכרון ומהיר — מונע קריסת זיכרון של yt-dlp/nodejs ב-Render)
            if RAPIDAPI_KEY and yt_id:
                r_res, r_err = try_rapidapi_download(yt_id, yt_url, os.path.join(CACHE_DIR, file_id), title, max_dur)
                print(f"[RAPIDAPI] host={RAPIDAPI_HOST} yt_id={yt_id} ok={bool(r_res)} err={r_err}", flush=True)
                if r_res:
                    _, rap_fname, rap_title = r_res
                    gc.collect()
                    return self._send_json(200, {
                        "ok": True,
                        "title": rap_title,
                        "audioUrl": f"{proto}://{host}/file/{rap_fname}",
                        "fileName": rap_fname,
                        "source": "rapidapi"
                    })
                errors.append(f"rapidapi: {r_err}")
            elif not RAPIDAPI_KEY:
                print("[RAPIDAPI] skipped: RAPIDAPI_KEY is empty", flush=True)

            # 1.5 גיבוי yt_dlp (רק אם RapidAPI לא מוגדר או נכשל)
            if (yt_url or query_text) and (time.time() - started) < 8.5:
                target = yt_url if yt_url else f"ytsearch1:{query_text}"
                client_list = (["mweb", "web_safari"], ["web"]) if HAS_COOKIES else (["mweb", "tv_embedded"],)
                for clients in client_list:
                    try:
                        title = ytdlp_download(target, out_tpl, clients, max_dur)
                        saved_path, saved_fname = find_cached_file(file_id)
                        if saved_path:
                            gc.collect()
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
                        errors.append(f"yt({clients[0] if clients else 'default'}): {err_s[:85]}")
                        if "not a bot" in err_s.lower():
                            break

            # 2. מרוץ מקבילי מהיר: Cobalt + Piped + Invidious (עד 6 שניות בלבד!)
            if (yt_url or yt_id) and (time.time() - started) < 9.0:
                try:
                    race_res = race_yt_fallbacks(yt_url, yt_id, os.path.join(CACHE_DIR, file_id), title, max_dur, timeout_sec=6.0)
                    if race_res:
                        _, r_fname, r_title, r_src = race_res
                        return self._send_json(200, {
                            "ok": True,
                            "title": r_title,
                            "audioUrl": f"{proto}://{host}/file/{r_fname}",
                            "fileName": r_fname,
                            "source": r_src
                        })
                    errors.append("cobalt+piped+invidious: unavailable")
                except Exception:
                    errors.append("cobalt+piped+invidious: timeout")

            # 3. גיבוי Audius + SoundCloud (רק אם נשאר תקציב זמן מתחת ל-12.5 שניות)
            if query_text and (time.time() - started) < 11.0:
                aud_res = try_audius_download(query_text, os.path.join(CACHE_DIR, file_id), max_dur)
                if aud_res:
                    _, aud_fname, aud_title = aud_res
                    return self._send_json(200, {
                        "ok": True,
                        "title": aud_title,
                        "audioUrl": f"{proto}://{host}/file/{aud_fname}",
                        "fileName": aud_fname,
                        "source": "audius"
                    })

            if query_text and (time.time() - started) < 12.5:
                try:
                    sc_title = ytdlp_search_and_download("scsearch3", query_text, out_tpl, None, max_dur)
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
                    errors.append(f"soundcloud: {str(exc)[:85]}")

            return self._send_json(500, {
                "ok": False,
                "error": "download_failed",
                "ms": int((time.time() - started) * 1000),
                "detail": " | ".join(errors)[:450]
            })

if __name__ == "__main__":
    threading.Thread(target=background_maintenance, daemon=True).start()
    print(f"Yudash Music Extractor listening on 0.0.0.0:{PORT} | hasApify={bool(APIFY_TOKENS)}({len(APIFY_TOKENS)}) | hasRapidApi={bool(RAPIDAPI_KEY)} host={RAPIDAPI_HOST}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), MusicHandler).serve_forever()