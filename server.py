import html as html_lib
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urljoin, urlparse
from urllib.request import Request, urlopen

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
CONFIG_FILE = BASE_DIR / "config.json"

CLOUD_MODE = (
    os.environ.get("CLOUD_MODE") == "1"
    or bool(os.environ.get("RENDER"))
    or bool(os.environ.get("RAILWAY_ENVIRONMENT"))
    or bool(os.environ.get("FLY_APP_NAME"))
)

DEFAULT_DOWNLOAD_DIR = (
    BASE_DIR / "downloads"
    if CLOUD_MODE
    else Path.home() / "Downloads" / "VideoDownloader"
)
HOST = os.environ.get("HOST", "0.0.0.0" if CLOUD_MODE else "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))
TEMP_JOB_TTL_SECONDS = 15 * 60

# Thread-safe storage for active and completed download jobs
JOBS = {}
JOBS_LOCK = threading.Lock()


def cleanup_old_jobs():
    while True:
        time.sleep(120)
        now = time.time()
        to_remove = []
        with JOBS_LOCK:
            for jid, job in list(JOBS.items()):
                finished_at = job.get("finished_at")
                if CLOUD_MODE and finished_at and (now - finished_at > TEMP_JOB_TTL_SECONDS):
                    to_remove.append((jid, job.get("filepath", "")))
            for jid, _ in to_remove:
                JOBS.pop(jid, None)
        for _, fpath in to_remove:
            if fpath:
                parent = Path(fpath).parent
                if parent.exists() and parent != BASE_DIR and parent != DEFAULT_DOWNLOAD_DIR:
                    shutil.rmtree(parent, ignore_errors=True)


def ensure_dir(path):
    try:
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        return p
    except Exception:
        fallback = BASE_DIR / "downloads"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def load_config():
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                dl_dir = ensure_dir(data.get("download_dir", str(DEFAULT_DOWNLOAD_DIR)))
                return {"download_dir": str(dl_dir)}
        except Exception:
            pass
    dl_dir = ensure_dir(DEFAULT_DOWNLOAD_DIR)
    return {"download_dir": str(dl_dir)}


def save_config(cfg):
    dl_dir = Path(cfg["download_dir"])
    dl_dir.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump({"download_dir": str(dl_dir)}, f, ensure_ascii=False, indent=2)


def strip_ansi(text):
    if not text:
        return ""
    return re.sub(r"\x1b\[[0-9;]*m", "", str(text)).strip()


def format_bytes(num):
    if not num or num <= 0:
        return "—"
    for unit in ["B", "KB", "MB", "GB"]:
        if num < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def format_duration(seconds):
    if not seconds:
        return ""
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DIRECT_MEDIA_EXTS = (".mp4", ".webm", ".mkv", ".mov", ".m4v", ".m3u8", ".mpd")


def get_origin(url):
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def is_valid_url(url):
    if not url or not isinstance(url, str):
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def is_safe_url(url):
    if not is_valid_url(url):
        return False
    if not CLOUD_MODE:
        return True
    parsed = urlparse(url.strip())
    host = parsed.hostname or ""
    if host.lower() in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return False
    try:
        ip = ipaddress.ip_address(socket.gethostbyname(host))
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False
    except Exception:
        return False
    return True


def fetch_html(url, referer=None, timeout=15):
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    req = Request(url, headers=headers)
    with urlopen(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if any(ctype.startswith(p) for p in ("video/", "audio/", "application/vnd.apple.mpegurl", "application/x-mpegurl")):
            return "", ctype, resp.geturl()
        raw = resp.read(2_500_000)  # max 2.5 MB HTML
        charset = "utf-8"
        m = re.search(r"charset=([\w-]+)", ctype)
        if m:
            charset = m.group(1)
        try:
            text = raw.decode(charset, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
        return text, ctype, resp.geturl()


def normalize_candidate_url(raw_url, base_url):
    if not raw_url:
        return ""
    u = html_lib.unescape(raw_url.strip())
    u = u.replace("\\/", "/").replace("\\u0026", "&").replace("\\u003d", "=")
    if u.startswith("//"):
        u = "https:" + u
    elif not u.startswith(("http://", "https://")):
        u = urljoin(base_url, u)
    return u


def score_media_url(url):
    low = url.lower()
    if any(skip in low for skip in ("doubleclick", "googlesyndication", "adsystem", "analytics", "pixel", "beacon", "trailer_thumb", "poster")):
        return -100
    score = 0
    if ".m3u8" in low:
        score += 50
    elif ".mpd" in low:
        score += 45
    elif ".mp4" in low:
        score += 40
    elif ".webm" in low or ".mov" in low or ".m4v" in low:
        score += 30
    if any(q in low for q in ("1080", "hd", "high", "master", "playlist")):
        score += 10
    if any(q in low for q in ("thumb", "preview", "sample", "small", "144p", "240p")):
        score -= 15
    return score


def extract_media_candidates_from_html(page_html, base_url):
    candidates = []
    iframes = []
    title = ""
    thumb = ""

    # Title / thumbnail metadata
    m_title = (
        re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', page_html, re.I)
        or re.search(r'<title[^>]*>(.*?)</title>', page_html, re.I | re.S)
    )
    if m_title:
        title = html_lib.unescape(re.sub(r"\s+", " ", m_title.group(1)).strip())

    m_thumb = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', page_html, re.I)
    if m_thumb:
        thumb = normalize_candidate_url(m_thumb.group(1), base_url)

    # 1. OpenGraph / Twitter video meta tags
    meta_patterns = [
        r'<meta[^>]+property=["\']og:video(?::url|:secure_url)?["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:video(?::url|:secure_url)?["\']',
        r'<meta[^>]+name=["\']twitter:player:stream["\'][^>]+content=["\']([^"\']+)["\']',
    ]
    for pat in meta_patterns:
        for m in re.findall(pat, page_html, re.I):
            candidates.append(normalize_candidate_url(m, base_url))

    # 2. <video src> and <source src>
    for m in re.findall(r'<(?:video|source)[^>]+src=["\']([^"\']+)["\']', page_html, re.I):
        candidates.append(normalize_candidate_url(m, base_url))

    # 3. JSON-LD contentUrl / embedUrl
    for m in re.findall(r'"contentUrl"\s*:\s*"([^"]+)"', page_html, re.I):
        candidates.append(normalize_candidate_url(m, base_url))
    for m in re.findall(r'"embedUrl"\s*:\s*"([^"]+)"', page_html, re.I):
        u = normalize_candidate_url(m, base_url)
        if is_valid_url(u):
            iframes.append(u)

    # 4. Raw .m3u8 / .mpd / .mp4 / .webm URLs inside HTML / inline JS
    unescaped_html = page_html.replace("\\/", "/")
    for m in re.findall(r'https?://[^\s"\'<>\\]+?\.(?:m3u8|mpd|mp4|webm|mov|m4v)(?:\?[^\s"\'<>\\]*)?', unescaped_html, re.I):
        candidates.append(normalize_candidate_url(m, base_url))

    # 5. Embedded iframes
    for m in re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', page_html, re.I):
        u = normalize_candidate_url(m, base_url)
        if is_valid_url(u) and not any(skip in u.lower() for skip in ("googletagmanager", "doubleclick", "facebook.com/tr", "recaptcha", "hcaptcha", "challenges.cloudflare")):
            iframes.append(u)

    # Deduplicate and rank
    seen = set()
    unique_candidates = []
    for c in candidates:
        if is_valid_url(c) and c not in seen:
            seen.add(c)
            sc = score_media_url(c)
            if sc > -50:
                unique_candidates.append((sc, c))
    unique_candidates.sort(key=lambda x: x[0], reverse=True)

    unique_iframes = []
    seen_if = set()
    for u in iframes:
        if u not in seen_if:
            seen_if.add(u)
            unique_iframes.append(u)

    return {
        "title": title,
        "thumbnail": thumb,
        "media_urls": [u for _, u in unique_candidates[:10]],
        "iframes": unique_iframes[:5],
    }


def discover_video_from_page(url, depth=0):
    """Fetch any webpage and discover playable video URLs (.m3u8, .mpd, .mp4, embeds)."""
    if not is_safe_url(url) or depth > 1:
        return {"title": "", "thumbnail": "", "media_urls": [], "iframes": [], "referer": url}

    low_path = urlparse(url).path.lower()
    if low_path.endswith(DIRECT_MEDIA_EXTS):
        return {
            "title": Path(low_path).stem or "video",
            "thumbnail": "",
            "media_urls": [url],
            "iframes": [],
            "referer": get_origin(url) + "/",
        }

    try:
        page_html, ctype, final_url = fetch_html(url, referer=get_origin(url) + "/")
    except Exception:
        return {"title": "", "thumbnail": "", "media_urls": [], "iframes": [], "referer": url}

    if not page_html:
        # Response itself is a direct video stream!
        return {
            "title": Path(urlparse(final_url).path).stem or "video",
            "thumbnail": "",
            "media_urls": [final_url],
            "iframes": [],
            "referer": get_origin(url) + "/",
        }

    result = extract_media_candidates_from_html(page_html, final_url)
    result["referer"] = final_url

    # If no direct media found, inspect embedded iframes (1 level deep)
    if not result["media_urls"] and result["iframes"] and depth == 0:
        for iframe_url in result["iframes"][:3]:
            sub = discover_video_from_page(iframe_url, depth=1)
            if sub.get("media_urls"):
                result["media_urls"].extend(sub["media_urls"])
                result["referer"] = iframe_url
                if not result["title"] and sub.get("title"):
                    result["title"] = sub["title"]
                if not result["thumbnail"] and sub.get("thumbnail"):
                    result["thumbnail"] = sub["thumbnail"]
                break

    return result


def build_base_ydl_headers(referer_url):
    return {
        "User-Agent": BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        "Referer": referer_url,
    }


def download_direct_stream(media_url, out_dir, referer_url, title_hint, update_job):
    """Fallback direct HTTP streaming downloader for raw .mp4/.webm/.mov links."""
    parsed = urlparse(media_url)
    ext = Path(parsed.path).suffix.lower()
    if ext not in (".mp4", ".webm", ".mkv", ".mov", ".m4v"):
        ext = ".mp4"
    safe_title = re.sub(r'[\\/*?:"<>|]+', "_", (title_hint or "video")).strip()[:100] or "video"
    filename = f"{safe_title}{ext}"
    out_path = Path(out_dir) / filename

    headers = {
        "User-Agent": BROWSER_UA,
        "Referer": referer_url,
        "Accept": "*/*",
    }
    req = Request(media_url, headers=headers)
    start_time = time.time()
    downloaded = 0
    with urlopen(req, timeout=30) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        with open(out_path, "wb") as f:
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                elapsed = max(time.time() - start_time, 0.001)
                speed_bps = downloaded / elapsed
                pct = (downloaded / total * 100) if total > 0 else 0
                eta_s = int((total - downloaded) / speed_bps) if (total > 0 and speed_bps > 0) else 0
                update_job(
                    status="downloading",
                    progress=round(min(pct, 99.9), 1),
                    speed=f"{format_bytes(speed_bps)}/s",
                    eta=f"{eta_s}s" if eta_s else "—",
                    downloaded=format_bytes(downloaded),
                    total=format_bytes(total) if total else "—",
                    message="جاري التحميل المباشر...",
                )
    return str(out_path), filename


def get_download_files(download_dir):
    folder = Path(download_dir)
    if not folder.exists():
        return []
    files = []
    for item in folder.iterdir():
        if item.is_file() and not item.name.endswith((".part", ".ytdl", ".temp")):
            stat = item.stat()
            files.append(
                {
                    "name": item.name,
                    "size": format_bytes(stat.st_size),
                    "size_bytes": stat.st_size,
                    "modified": time.strftime(
                        "%Y-%m-%d %H:%M", time.localtime(stat.st_mtime)
                    ),
                    "mtime": stat.st_mtime,
                    "ext": item.suffix.lstrip(".").upper(),
                }
            )
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return files[:30]


def run_download_job(job_id, url, quality, download_dir, custom_referer=""):
    def update_job(**kwargs):
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id].update(kwargs)

    def progress_hook(d):
        status = d.get("status")
        if status == "downloading":
            downloaded = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            percent = (downloaded / total * 100) if total > 0 else 0
            speed = strip_ansi(d.get("_speed_str", ""))
            eta = strip_ansi(d.get("_eta_str", ""))
            update_job(
                status="downloading",
                progress=round(min(percent, 99.9), 1),
                speed=speed or "—",
                eta=eta or "—",
                downloaded=format_bytes(downloaded),
                total=format_bytes(total) if total else "—",
                message="جاري التحميل...",
            )
        elif status == "finished":
            filename = Path(d.get("filename", "")).name
            update_job(
                status="processing",
                progress=99.0,
                filename=filename,
                message="جاري دمج الصوت والفيديو وحفظ الملف...",
            )

    job_dir = Path(download_dir) / job_id if CLOUD_MODE else Path(download_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(job_dir / "%(title).120B [%(id)s].%(ext)s")

    base_referer = custom_referer.strip() if is_valid_url(custom_referer) else (get_origin(url) + "/")
    ydl_opts = {
        "outtmpl": out_template,
        "progress_hooks": [progress_hook],
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": False,
        "windowsfilenames": True,
        "concurrent_fragment_downloads": 4,
        "geo_bypass": True,
        "http_headers": build_base_ydl_headers(base_referer),
    }

    if quality == "audio":
        ydl_opts.update(
            {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ],
            }
        )
    elif quality in ("1080", "720", "480", "360"):
        h = int(quality)
        ydl_opts.update(
            {
                "format": f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={h}]+bestaudio/best[height<={h}]/best",
                "merge_output_format": "mp4",
            }
        )
    else:
        # best
        ydl_opts.update(
            {
                "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
                "merge_output_format": "mp4",
            }
        )

    def finalize_job(title, final_path):
        filename = Path(final_path).name if final_path else ""
        update_job(
            status="completed",
            progress=100.0,
            title=title,
            filename=filename,
            filepath=final_path,
            download_url=f"/api/file?id={job_id}" if final_path else "",
            finished_at=time.time(),
            download_dir=download_dir,
            speed="—",
            eta="0s",
            message="تم تجهيز الملف بنجاح!" if CLOUD_MODE else "تم التحميل بنجاح وحفظ الفيديو في الحاسوب!",
        )

    def try_ytdlp_download(target_url, extra_headers=None, force_generic=False):
        opts = dict(ydl_opts)
        if extra_headers:
            opts["http_headers"] = extra_headers
        if force_generic:
            opts["force_generic_extractor"] = True
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target_url, download=True)
            title = info.get("title") or "فيديو"
            final_path = ""
            if info.get("requested_downloads"):
                final_path = info["requested_downloads"][0].get("filepath", "")
            if quality == "audio" and final_path:
                audio_candidate = Path(final_path).with_suffix(".mp3")
                if audio_candidate.exists():
                    final_path = str(audio_candidate)
            if not final_path or not Path(final_path).exists():
                candidates = sorted(
                    [p for p in job_dir.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))],
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if candidates:
                    final_path = str(candidates[0])
            return title, final_path

    # Stage 1: Standard yt-dlp extraction (1000+ supported sites + generic)
    first_error = ""
    try:
        title, final_path = try_ytdlp_download(url)
        finalize_job(title, final_path)
        return
    except Exception as e:
        first_error = strip_ansi(str(e))

    # Stage 2: Deep HTML / iframe / HLS / MP4 scraper fallback for ANY unknown site
    update_job(status="starting", progress=0, message="الموقع غير معروف — جاري البحث العميق عن الفيديو داخل الصفحة...")
    discovered = discover_video_from_page(url)
    referer_url = discovered.get("referer") or url
    title_hint = discovered.get("title") or "video"

    for candidate in discovered.get("media_urls", []):
        if not is_safe_url(candidate):
            continue
        # Try yt-dlp on discovered stream URL (handles .m3u8, .mpd, .mp4 with audio merge)
        try:
            title, final_path = try_ytdlp_download(
                candidate,
                extra_headers=build_base_ydl_headers(referer_url),
                force_generic=False,
            )
            finalize_job(title_hint if title in ("", "video") else title, final_path)
            return
        except Exception:
            pass

        # Stage 3: Raw direct HTTP streaming fallback for plain video files
        low_path = urlparse(candidate).path.lower()
        if not low_path.endswith((".m3u8", ".mpd")) and quality != "audio":
            try:
                final_path, _ = download_direct_stream(candidate, job_dir, referer_url, title_hint, update_job)
                finalize_job(title_hint, final_path)
                return
            except Exception:
                pass

    # If still failed, try embedded iframes directly with yt-dlp
    for iframe_url in discovered.get("iframes", []):
        if not is_safe_url(iframe_url):
            continue
        try:
            title, final_path = try_ytdlp_download(
                iframe_url,
                extra_headers=build_base_ydl_headers(referer_url),
            )
            finalize_job(title, final_path)
            return
        except Exception:
            pass

    err_msg = first_error or "لم يتم العثور على رابط فيديو قابل للتحميل في هذه الصفحة."
    update_job(
        status="error",
        error=err_msg,
        message=f"تعذّر استخراج الفيديو من هذا الموقع: {err_msg}",
    )


class DownloaderHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Keep console output clean
        return

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/health":
            self.send_json({"ok": True})
            return

        if path == "/api/status":
            cfg = load_config()
            self.send_json(
                {
                    "ok": True,
                    "yt_dlp_installed": yt_dlp is not None,
                    "download_dir": cfg["download_dir"],
                    "cloud_mode": CLOUD_MODE,
                }
            )
            return

        if path == "/api/file":
            job_id = (qs.get("id", [""])[0]).strip()
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job or not job.get("filepath"):
                self.send_json({"error": "الملف غير موجود أو انتهت صلاحيته"}, status=404)
                return
            fpath = Path(job["filepath"])
            if not fpath.exists() or not fpath.is_file():
                self.send_json({"error": "الملف غير موجود أو تم حذفه"}, status=404)
                return
            mime, _ = mimetypes.guess_type(str(fpath))
            size = fpath.stat().st_size
            safe_ascii = re.sub(r'[^\x20-\x7E]+', '_', fpath.name).replace('"', '') or f"video{fpath.suffix}"
            utf8_name = quote(fpath.name, safe="")
            self.send_response(200)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{utf8_name}',
            )
            self.end_headers()
            with open(fpath, "rb") as f:
                while True:
                    chunk = f.read(64 * 1024)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
            return

        if path == "/api/info":
            if yt_dlp is None:
                self.send_json(
                    {"error": "مكتبة yt-dlp غير مثبتة. قم بتشغيل start.bat لتثبيتها."},
                    status=500,
                )
                return
            url = (qs.get("url", [""])[0]).strip()
            if not is_safe_url(url):
                self.send_json({"error": "يرجى إدخال رابط عام صحيح يبدأ بـ http:// أو https://"}, status=400)
                return
            try:
                opts = {
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                    "skip_download": True,
                    "geo_bypass": True,
                    "http_headers": build_base_ydl_headers(get_origin(url) + "/"),
                }
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                self.send_json(
                    {
                        "title": info.get("title") or "بدون عنوان",
                        "thumbnail": info.get("thumbnail") or "",
                        "duration": format_duration(info.get("duration")),
                        "uploader": info.get("uploader") or info.get("channel") or "",
                        "platform": info.get("extractor_key") or info.get("extractor") or "Web",
                        "url": url,
                    }
                )
            except Exception as e:
                # Fallback: deep HTML / iframe / HLS / MP4 discovery
                discovered = discover_video_from_page(url)
                if discovered.get("media_urls") or discovered.get("iframes"):
                    self.send_json(
                        {
                            "title": discovered.get("title") or "فيديو مكتشف تلقائياً",
                            "thumbnail": discovered.get("thumbnail") or "",
                            "duration": "",
                            "uploader": urlparse(url).netloc,
                            "platform": "Auto-Detected",
                            "url": url,
                        }
                    )
                    return
                self.send_json(
                    {"error": f"تعذر قراءة الرابط: {strip_ansi(str(e))}"},
                    status=400,
                )
            return

        if path == "/api/progress":
            job_id = (qs.get("id", [""])[0]).strip()
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job:
                self.send_json({"error": "المهمة غير موجودة"}, status=404)
                return
            safe_job = {k: v for k, v in job.items() if k != "filepath"}
            self.send_json(safe_job)
            return

        if path == "/api/downloads":
            cfg = load_config()
            files = get_download_files(cfg["download_dir"])
            self.send_json({"download_dir": cfg["download_dir"], "files": files})
            return

        if path == "/api/config":
            self.send_json(load_config())
            return

        # Static file serving
        if path == "/":
            file_path = PUBLIC_DIR / "index.html"
        else:
            rel = path.lstrip("/")
            file_path = (PUBLIC_DIR / rel).resolve()
            if not str(file_path).startswith(str(PUBLIC_DIR.resolve())):
                self.send_response(403)
                self.end_headers()
                return

        if file_path.exists() and file_path.is_file():
            content = file_path.read_bytes()
            mime, _ = mimetypes.guess_type(str(file_path))
            self.send_response(200)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/download":
            if yt_dlp is None:
                self.send_json(
                    {"error": "مكتبة yt-dlp غير مثبتة. قم بتشغيل start.bat لتثبيتها."},
                    status=500,
                )
                return
            try:
                body = self.read_json()
            except Exception:
                self.send_json({"error": "بيانات غير صالحة"}, status=400)
                return

            url = (body.get("url") or "").strip()
            quality = (body.get("quality") or "best").strip()
            custom_referer = (body.get("referer") or "").strip()
            if not is_safe_url(url):
                self.send_json({"error": "يرجى إدخال رابط فيديو عام صحيح"}, status=400)
                return

            cfg = load_config()
            job_id = str(uuid.uuid4())
            with JOBS_LOCK:
                JOBS[job_id] = {
                    "id": job_id,
                    "url": url,
                    "quality": quality,
                    "status": "starting",
                    "progress": 0,
                    "speed": "—",
                    "eta": "—",
                    "downloaded": "0 B",
                    "total": "—",
                    "filename": "",
                    "title": "",
                    "download_dir": cfg["download_dir"],
                    "message": "جاري التحضير للتحميل...",
                    "error": "",
                }

            t = threading.Thread(
                target=run_download_job,
                args=(job_id, url, quality, cfg["download_dir"], custom_referer),
                daemon=True,
            )
            t.start()
            self.send_json({"id": job_id, "status": "starting"})
            return

        if path == "/api/open-folder":
            cfg = load_config()
            dl_dir = Path(cfg["download_dir"])
            dl_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.startfile(str(dl_dir))
                self.send_json({"ok": True, "download_dir": str(dl_dir)})
            except Exception as e:
                self.send_json({"error": str(e)}, status=500)
            return

        if path == "/api/config":
            try:
                body = self.read_json()
                new_dir = (body.get("download_dir") or "").strip()
                if not new_dir:
                    self.send_json({"error": "المسار فارغ"}, status=400)
                    return
                save_config({"download_dir": new_dir})
                self.send_json({"ok": True, "download_dir": str(Path(new_dir))})
            except Exception as e:
                self.send_json({"error": f"تعذر حفظ المسار: {str(e)}"}, status=400)
            return

        self.send_json({"error": "غير موجود"}, status=404)


def main():
    cfg = load_config()
    if CLOUD_MODE:
        threading.Thread(target=cleanup_old_jobs, daemon=True).start()
    print("=" * 50)
    print("  محمل الفيديوهات المباشر")
    print(f"  الوضع: {'Cloud (أي جهاز عبر المتصفح)' if CLOUD_MODE else 'Local (حاسوبك)'}")
    print(f"  العنوان: http://{HOST}:{PORT}")
    print(f"  مجلد الحفظ: {cfg['download_dir']}")
    print("=" * 50)
    if yt_dlp is None:
        print("  [تنبيه] yt-dlp غير مثبت بعد! شغّل: python -m pip install yt-dlp")
    server = ThreadingHTTPServer((HOST, PORT), DownloaderHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nتم إيقاف الخادم.")
        server.server_close()


if __name__ == "__main__":
    main()
