"""Sound Grabber API - Vercel Python function.

POST /api/audio  {"url": "https://..."}  ->  audio file download.

Pulls the audio-only stream yt-dlp finds (TikTok serves a plain m4a, YouTube
serves m4a/webm), so no ffmpeg transcode is needed: the file is renamed from the
video's own metadata and streamed back.
"""

import json
import os
import re
import shutil
import tempfile
import unicodedata
from http.server import BaseHTTPRequestHandler

import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget

MAX_BODY = 64 * 1024
# Vercel caps a function response at 4.5 MB, so keep the file under it.
MAX_AUDIO_BYTES = 4_400_000
MIME = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
}
BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')
NOISE = re.compile(
    r"[\(\[]([^\)\]]*?(official|lyrics?|audio|video|visuali[sz]er|remaster|"
    r"hd|hq|mv|m/v|4k|8k|explicit|clean|performance)[^\)\]]*?)[\)\]]",
    re.I,
)


def sanitize(name):
    name = unicodedata.normalize("NFKC", name or "")
    name = BAD.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .-_")
    return name[:110].strip() or "audio"


def clean_title(title):
    """Drop the (Official Video) / [Lyrics] clutter YouTube titles carry."""
    title = NOISE.sub(" ", title or "")
    title = re.sub(r"\s+", " ", title).strip(" -–—|")
    return title


def build_name(info):
    artist = (info.get("artist") or info.get("creator") or info.get("album_artist") or "").strip()
    track = (info.get("track") or "").strip()
    title = clean_title(info.get("title") or "")
    uploader = (info.get("uploader") or info.get("channel") or "").strip()
    if not artist:
        artist = uploader
    if not track:
        track = title
    low_track, low_artist = track.lower(), artist.lower()
    if track and artist and low_artist not in low_track and low_track not in low_artist:
        base = "%s - %s" % (artist, track)
    elif track:
        base = track
    else:
        base = artist or "audio"
    return sanitize(base)


def friendly_error(exc):
    msg = str(exc) or exc.__class__.__name__
    low = msg.lower()
    if "unsupported url" in low:
        return "اللينك مش مدعوم. حط لينك تيك توك أو يوتيوب."
    if "private" in low:
        return "الفيديو ده خاص، مش هينفع أنزله."
    if "too big" in low:
        return "الأغنية أكبر من الحد المسموح على السيرفر (4.5 ميجا). جرب مقطع أقصر."
    if "unavailable" in low or "not available" in low:
        return "الفيديو مش متاح (ممكن يكون اتحذف أو محجوب على السيرفر)."
    if "login" in low or "cookies" in low or "sign in" in low or "bot" in low:
        return "الموقع رفض الطلب من السيرفر (بيطلب تسجيل دخول)."
    if "timed out" in low or "timeout" in low:
        return "التنزيل خد وقت أطول من المسموح."
    return "حصل خطأ أثناء التنزيل: %s" % msg[:280]


def _download(url, fmt):
    tmp = tempfile.mkdtemp(prefix="sg-", dir="/tmp")
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "cachedir": False,
        "retries": 2,
        "socket_timeout": 20,
        "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
        "format": fmt,
    }
    try:
        opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception:
        pass

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info.get("entries"):
            info = list(info["entries"])[0]
        path = None
        try:
            candidate = ydl.prepare_filename(info)
            if os.path.exists(candidate):
                path = candidate
        except Exception:
            path = None
        if path is None:
            files = [os.path.join(tmp, f) for f in os.listdir(tmp)
                     if not f.endswith((".part", ".ytdl"))]
            files = [f for f in files if os.path.isfile(f)]
            if files:
                path = max(files, key=os.path.getsize)

    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError("the download produced no file")
    return path, info


def grab(url):
    """Download the audio for url. Returns (bytes, filename, mimetype)."""
    path, info = _download(url, "bestaudio[ext=m4a]/bestaudio/best")
    try:
        if os.path.getsize(path) > MAX_AUDIO_BYTES:
            # Too heavy for the response limit: take the lightest audio stream.
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)
            path, info = _download(url, "worstaudio[ext=m4a]/worstaudio/best")
        size = os.path.getsize(path)
        if size > MAX_AUDIO_BYTES:
            raise RuntimeError("file too big for this server: %.1f MB" % (size / 1e6))
        name = build_name(info)
        ext = os.path.splitext(path)[1].lower()
        with open(path, "rb") as fh:
            data = fh.read()
        return data, name + ext, MIME.get(ext, "application/octet-stream")
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


class handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, message):
        self._send(code, json.dumps({"error": message}, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self):
        if self.path.split("?")[0] == "/api/health":
            return self._send(200, b"ok", "text/plain; charset=utf-8")
        return self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return self._error(400, "طلب غير صالح")
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
            url = str(payload.get("url") or "").strip()
        except Exception:
            return self._error(400, "طلب غير صالح")
        if not url.lower().startswith(("http://", "https://")):
            return self._error(400, "حط لينك كامل يبدأ بـ http")

        try:
            data, filename, mime = grab(url)
        except Exception as exc:
            return self._error(400, friendly_error(exc))

        ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "audio.m4a"
        from urllib.parse import quote
        self._send(200, data, mime, {
            "Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s"
                                   % (ascii_name, quote(filename)),
        })
