"""Sound Grabber API - Vercel Python function.

POST /api/audio  {"url": "https://..."}  ->  audio file download.

Pulls the audio-only stream yt-dlp finds (TikTok serves a plain m4a, YouTube
serves m4a/webm), so no ffmpeg transcode is needed: the file is renamed from the
video's own metadata and streamed back.

DRM protected services (Spotify, Apple Music, Tidal, Deezer, Amazon Music,
Anghami) refuse by design: for those links the track is identified from the
link itself and the same song is downloaded from SoundCloud instead.
"""

import json
import os
import re
import shutil
import tempfile
import time
import unicodedata
from http.server import BaseHTTPRequestHandler
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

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

# Services that only serve DRM protected audio: yt-dlp cannot and will not grab them.
DRM_HOSTS = (
    "spotify.com",
    "music.apple.com",
    "itunes.apple.com",
    "tidal.com",
    "deezer.com",
    "anghami.com",
    "qobuz.com",
    "beatport.com",
    "pandora.com",
)
SPOTIFY_TRACK = re.compile(r"track[/:]([A-Za-z0-9]{22})")
JSON_STR = r'((?:[^"\\]|\\.)*)'
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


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
    if "drm" in low:
        return "اللينك محمي بـ DRM، وجربت أجيب الأغنية من مصدر تاني ومعرفتش."
    if "unsupported url" in low:
        return "اللينك مش مدعوم. حط لينك تيك توك أو يوتيوب أو أغنية."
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


def _ydl(opts):
    """Build a YoutubeDL, dropping browser impersonation when it is unavailable."""
    try:
        return yt_dlp.YoutubeDL(opts)
    except Exception:
        if "impersonate" not in opts:
            raise
        opts = dict(opts)
        opts.pop("impersonate", None)
        return yt_dlp.YoutubeDL(opts)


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

    with _ydl(opts) as ydl:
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


def _read_audio(url, fmt="bestaudio[ext=m4a]/bestaudio/best"):
    """Download and return (bytes, extension, info), enforcing the size cap."""
    path, info = _download(url, fmt)
    try:
        if os.path.getsize(path) > MAX_AUDIO_BYTES:
            # Too heavy for the response limit: take the lightest audio stream.
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)
            path, info = _download(url, "worstaudio[ext=m4a]/worstaudio/best")
        size = os.path.getsize(path)
        if size > MAX_AUDIO_BYTES:
            raise RuntimeError("file too big for this server: %.1f MB" % (size / 1e6))
        ext = os.path.splitext(path)[1].lower()
        with open(path, "rb") as fh:
            data = fh.read()
        return data, ext, info
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


# ------------------------------------------------------- DRM fallback sources

class FallbackError(Exception):
    """The link is DRM protected and no other source had the track."""


def is_drm_url(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    if host.startswith("music.amazon."):
        return True
    return any(host == h or host.endswith("." + h) for h in DRM_HOSTS)


def _http_get(url, timeout=15):
    req = Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    with urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, "replace")


def _spotify_meta(url):
    """Title, artist and duration straight from the public embed page."""
    meta = {"title": "", "artist": "", "duration": 0}
    match = SPOTIFY_TRACK.search(url)
    if not match:
        return meta
    try:
        page = _http_get("https://open.spotify.com/embed/track/%s" % match.group(1))
    except Exception:
        page = ""
    if page:
        pair = re.search(
            r'"title":"%s","artists":\[\{"name":"%s"' % (JSON_STR, JSON_STR), page, re.S
        )
        if pair:
            try:
                meta["title"] = json.loads('"%s"' % pair.group(1))
                meta["artist"] = json.loads('"%s"' % pair.group(2))
            except Exception:
                meta["title"], meta["artist"] = pair.group(1), pair.group(2)
        dur = re.search(r'"duration":(\d{3,8})', page)
        if dur:
            meta["duration"] = int(dur.group(1)) / 1000.0
    if not meta["title"]:
        try:
            data = json.loads(_http_get("https://open.spotify.com/oembed?url=" + quote(url, safe="")))
            meta["title"] = (data.get("title") or "").strip()
        except Exception:
            pass
    return meta


def _clean_artist(artist):
    """Trim the service name a page title carries: 'Queen - Apple Music' -> 'Queen'."""
    artist = re.split(r"\s+[-\u2013\u2014]\s+", artist or "")[0]
    artist = re.sub(r"\s+on\s+Apple\s+Music$", "", artist, flags=re.I)
    return artist.strip()


def _generic_meta(url):
    """Best effort title/artist from any other DRM service's page title."""
    meta = {"title": "", "artist": "", "duration": 0}
    try:
        page = _http_get(url)
    except Exception:
        return meta
    match = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    if not match:
        return meta
    raw = re.sub(r"<[^>]+>", " ", match.group(1))
    raw = raw.replace("&amp;", "&").replace("&#39;", "'").replace("&quot;", '"')
    raw = re.sub(r"\s+", " ", raw).strip().lstrip("\u200e\u200f")
    head = re.split(r"\s+\|\s+", raw)[0].strip()
    by = re.search(
        r"^(.*?)\s+-\s+(?:Song|Album|Single)(?:\s+with\s+Lyrics)?\s+by\s+(.+)$", head, re.I
    )
    if by:
        meta["title"] = by.group(1).strip()
        meta["artist"] = _clean_artist(by.group(2))
        return meta
    parts = re.split(r"\s+[-\u2013\u2014]\s+", head, maxsplit=1)
    meta["title"] = parts[0].strip()
    if len(parts) > 1:
        meta["artist"] = _clean_artist(parts[1])
    return meta


def resolve_track(url):
    host = (urlparse(url).hostname or "").lower()
    if "spotify.com" in host:
        meta = _spotify_meta(url)
        if meta["title"]:
            return meta
    return _generic_meta(url)


def _norm(text):
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = re.sub(r"[\u064b-\u0652]", "", text)
    text = re.sub(r"[^\w\u0600-\u06ff]+", " ", text)
    return " ".join(text.split())


NOISE_WORDS = ("cover", "remix", "karaoke", "instrumental", "slowed", "reverb",
               "nightcore", "sped up", "8d audio", "reaction")


def _score(candidate, meta):
    title = _norm(meta.get("title"))
    artist = _norm(meta.get("artist"))
    cand_title = _norm(candidate.get("title"))
    cand_user = _norm(candidate.get("uploader"))
    score = 0.0
    if title:
        if title in cand_title:
            score += 6
        else:
            words = [w for w in title.split() if len(w) > 2]
            if words:
                hits = sum(1 for w in words if w in cand_title)
                score += 6.0 * hits / len(words)
    if artist:
        if artist in cand_title or artist in cand_user:
            score += 4
        else:
            words = [w for w in artist.split() if len(w) > 2]
            if words:
                hits = sum(1 for w in words if w in cand_title or w in cand_user)
                score += 4.0 * hits / len(words)
    duration = candidate.get("duration") or 0
    target = meta.get("duration") or 0
    # A short clip or preview is not the song when the real track is long.
    if duration and duration < 45 and (not target or target > 90):
        score -= 3
    if duration and target:
        diff = abs(duration - target)
        if diff <= 6:
            score += 3
        elif diff <= 20:
            score += 1.5
        elif diff > 90:
            score -= 2.5
    for word in NOISE_WORDS:
        if word in cand_title and word not in title:
            score -= 2
    return score


SEARCH_SOURCES = (("sc", "soundcloud"), ("yt", "youtube"))


def _search(kind, query, limit=6):
    """Search SoundCloud or YouTube through yt-dlp and return plain candidates."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "cachedir": False,
        "socket_timeout": 15,
        "skip_download": True,
        # One unplayable hit must not kill the whole search.
        "ignoreerrors": True,
    }
    if kind == "yt":
        opts["extract_flat"] = "in_playlist"
    try:
        opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception:
        pass
    prefix = "scsearch" if kind == "sc" else "ytsearch"
    with _ydl(opts) as ydl:
        info = ydl.extract_info("%s%d:%s" % (prefix, limit, query), download=False)
    found = []
    for entry in (info or {}).get("entries") or []:
        if not entry:
            continue
        link = entry.get("webpage_url") or entry.get("url") or ""
        if not link.startswith("http"):
            continue
        found.append({
            "url": link,
            "title": entry.get("title") or "",
            "duration": entry.get("duration") or 0,
            "uploader": entry.get("uploader") or entry.get("channel") or "",
        })
    return found


def fallback_grab(url):
    """Identify the DRM protected track and download it from another source."""
    meta = resolve_track(url)
    title = (meta.get("title") or "").strip()
    artist = (meta.get("artist") or "").strip()
    if not title and not artist:
        raise FallbackError("اللينك محمي بـ DRM، ومعرفتش أطلع منه اسم الأغنية.")

    queries = []
    if title and artist:
        queries.append("%s %s" % (artist, title))
    if title:
        queries.append(title)

    deadline = time.time() + 42
    tried = set()
    last_error = None
    for query in queries[:2]:
        for kind, label in SEARCH_SOURCES:
            if time.time() > deadline:
                break
            try:
                candidates = _search(kind, query)
            except Exception as exc:
                last_error = exc
                continue
            candidates.sort(key=lambda c: _score(c, meta), reverse=True)
            for candidate in candidates[:2]:
                link = candidate["url"]
                if link in tried or _score(candidate, meta) < 2:
                    continue
                tried.add(link)
                try:
                    data, ext, info = _read_audio(link)
                except Exception as exc:
                    last_error = exc
                    continue
                if title and artist:
                    name = sanitize("%s - %s" % (artist, title))
                else:
                    name = sanitize(title or artist)
                return (data, name + ext, MIME.get(ext, "application/octet-stream"),
                        label, meta)
    if last_error is not None and "drm" in str(last_error).lower():
        raise last_error
    raise FallbackError("اللينك محمي بـ DRM، وجربت أجيب الأغنية من مصدر تاني ومعرفتش.")


def grab(url):
    """Download the audio for url. Returns (bytes, filename, mimetype, source, meta)."""
    if is_drm_url(url):
        return fallback_grab(url)
    try:
        data, ext, info = _read_audio(url)
    except Exception as exc:
        if "drm" in str(exc).lower():
            return fallback_grab(url)
        raise
    return data, build_name(info) + ext, MIME.get(ext, "application/octet-stream"), "", info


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
            data, filename, mime, source, meta = grab(url)
        except FallbackError as exc:
            return self._error(400, str(exc))
        except Exception as exc:
            return self._error(400, friendly_error(exc))

        ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "audio.m4a"
        extra = {
            "Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s"
                                   % (ascii_name, quote(filename)),
        }
        if source:
            extra["X-Sound-Fallback"] = source
            extra["X-Sound-Title"] = quote(meta.get("title") or "")
            extra["X-Sound-Artist"] = quote(meta.get("artist") or "")
        self._send(200, data, mime, extra)
