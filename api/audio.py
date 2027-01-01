"""Sound Grabber API - audio or video from any link, streamed from the source.

One WSGI app behind /api/audio:

  POST {"action":"formats","url":...}
       -> JSON: title, artist, duration, thumbnail and the options that really
          exist for that link (audio bitrates, video heights), best first.

  POST {"action":"download","url":...,"mode":"audio"|"video","option":"a-high"}
       -> the file itself, streamed.

  GET  /api/health
  GET  /api/audio?selftest=BYTES   -> BYTES of zeros, to measure the size ceiling.

Why the response is streamed with no Content-Length: Vercel caps a buffered
function response at 4.5 MB but not a streamed one, so a video only works when
the bytes leave the function as they arrive. Nothing is buffered in memory.

DRM services (Spotify, Apple Music, Tidal, Deezer, Amazon Music, Anghami) are
refused by design: the track is identified from the link and the same track is
taken from SoundCloud/YouTube instead, in whichever mode was asked for.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from urllib.parse import quote, urlparse
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget

MAX_BODY = 64 * 1024
CHUNK = 256 * 1024
CACHE_TTL = 300
MIME = {
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".mp3": "audio/mpeg",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".webm": "video/webm",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
}
BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')
NOISE = re.compile(
    r"[\(\[]([^\)\]]*?(official|lyrics?|audio|video|visuali[sz]er|remaster|"
    r"hd|hq|mv|m/v|4k|8k|explicit|clean|performance)[^\)\]]*?)[\)\]]",
    re.I,
)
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

_CACHE = {}


# --------------------------------------------------------------- text helpers

def sanitize(name):
    name = unicodedata.normalize("NFKC", name or "")
    name = BAD.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .-_")
    return name[:110].strip() or "media"


def clean_title(title):
    title = NOISE.sub(" ", title or "")
    title = re.sub(r"\s+", " ", title).strip(" -\u2013\u2014|")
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
        base = artist or "media"
    return sanitize(base)


# --------------------------------------------------------------------- ffmpeg

def _ffmpeg():
    """Path to a usable ffmpeg, or None. Without it only ready-made streams work."""
    if _ffmpeg.path is not None:
        return _ffmpeg.path or None
    _ffmpeg.path = ""
    for candidate in (_imageio_ffmpeg(), shutil.which("ffmpeg")):
        if not candidate:
            continue
        try:
            out = subprocess.run([candidate, "-version"], capture_output=True, timeout=15)
            if out.returncode == 0:
                _ffmpeg.path = candidate
                break
        except Exception:
            continue
    return _ffmpeg.path or None


_ffmpeg.path = None


def _imageio_ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


# ------------------------------------------------------------------ yt-dlp io

def _ydl(opts):
    try:
        return yt_dlp.YoutubeDL(opts)
    except Exception:
        if "impersonate" not in opts:
            raise
        opts = dict(opts)
        opts.pop("impersonate", None)
        return yt_dlp.YoutubeDL(opts)


def _base_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "cachedir": False,
        "socket_timeout": 20,
        "retries": 2,
    }
    try:
        opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception:
        pass
    return opts


def resolve(url):
    """Extract (and cache) the link's metadata and its real format list."""
    hit = _CACHE.get(url)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    opts = _base_opts()
    opts["skip_download"] = True
    with _ydl(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("entries"):
        info = list(info["entries"])[0]
    if not info:
        raise RuntimeError("no media found at that link")
    info["_source_url"] = url
    _CACHE[url] = (time.time(), info)
    if len(_CACHE) > 40:
        oldest = min(_CACHE, key=lambda k: _CACHE[k][0])
        _CACHE.pop(oldest, None)
    return info


def _size(fmt):
    return fmt.get("filesize") or fmt.get("filesize_approx") or 0


def _is_direct(fmt):
    return (fmt.get("protocol") or "").startswith("http")


def _height(fmt):
    return int(fmt.get("height") or 0)


def _formats(info):
    formats = info.get("formats") or []
    if not formats and info.get("url"):
        formats = [info]
    return [f for f in formats if f.get("url") or f.get("fragments")]


def _audio_only(info):
    return [f for f in _formats(info)
            if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")]


def _muxed(info):
    return [f for f in _formats(info)
            if f.get("acodec") not in (None, "none") and f.get("vcodec") not in (None, "none")]


def _video_only(info):
    return [f for f in _formats(info)
            if f.get("vcodec") not in (None, "none") and f.get("acodec") in (None, "none")]


def _rank_audio(fmt):
    """Prefer m4a (plays everywhere), then bitrate."""
    ext_rank = {"m4a": 3, "mp4": 2, "webm": 1}.get(fmt.get("ext"), 0)
    return (1 if _is_direct(fmt) else 0, ext_rank, fmt.get("abr") or fmt.get("tbr") or 0)


def _best_audio(info):
    pool = [f for f in _audio_only(info) if _is_direct(f)] or _audio_only(info)
    if not pool:
        return None
    return max(pool, key=_rank_audio)


def _worst_audio(info):
    pool = [f for f in _audio_only(info) if _is_direct(f)] or _audio_only(info)
    if not pool:
        return None
    return min(pool, key=_rank_audio)


def _codec_rank(codec):
    """H.264 plays everywhere, then VP9, then AV1."""
    if codec.startswith("avc1"):
        return 3
    if codec.startswith(("vp9", "vp09", "vp0")):
        return 2
    if codec.startswith("av01"):
        return 1
    return 0


def _best_video_at(info, height):
    pool = [f for f in _video_only(info) if _height(f) == height]
    if not pool:
        return None
    def rank(f):
        codec = (f.get("vcodec") or "")
        return (1 if _is_direct(f) else 0,
                _codec_rank(codec),
                1 if f.get("ext") == "mp4" else 0,
                f.get("tbr") or 0)
    return max(pool, key=rank)


def _muxed_at(info, height):
    pool = [f for f in _muxed(info) if _height(f) == height]
    if not pool:
        return None
    return max(pool, key=lambda f: (1 if _is_direct(f) else 0, f.get("tbr") or 0))


def _heights(info):
    heights = {_height(f) for f in _video_only(info)} | {_height(f) for f in _muxed(info)}
    return sorted([h for h in heights if h >= 100], reverse=True)


# ------------------------------------------------------------------- options

def _fmt_size(num):
    if not num:
        return None
    if num >= 1_000_000_000:
        return "%.1f GB" % (num / 1e9)
    return "%.0f MB" % (num / 1e6) if num >= 1_000_000 else "%.0f KB" % (num / 1e3)


def build_options(info):
    """The choices that genuinely exist for this link, best first."""
    audio = []
    ffmpeg_ok = bool(_ffmpeg())
    best_a = _best_audio(info)
    low_a = _worst_audio(info)
    can_extract = ffmpeg_ok and bool(_muxed(info))
    if best_a or can_extract:
        bitrate = (best_a or {}).get("abr") or (best_a or {}).get("tbr") or 0
        audio.append({
            "key": "a-high",
            "label": "صوت - أعلى جودة" + (" (%d kbps)" % round(bitrate) if bitrate else ""),
            "ext": "m4a",
            "size": _fmt_size(_size(best_a)) if best_a else None,
            "mb": round(_size(best_a) / 1e6, 1) if best_a and _size(best_a) else None,
        })
        if low_a and _size(low_a) and _size(best_a) and _size(low_a) < _size(best_a) * 0.8:
            audio.append({
                "key": "a-low",
                "label": "صوت - حجم أصغر (%d kbps)" % round(low_a.get("abr") or low_a.get("tbr") or 0),
                "ext": "m4a",
                "size": _fmt_size(_size(low_a)),
                "mb": round(_size(low_a) / 1e6, 1),
            })
        if ffmpeg_ok:
            audio.append({"key": "a-mp3", "label": "صوت - MP3 192", "ext": "mp3",
                          "size": None, "mb": None})

    video = []
    best_a_size = _size(best_a) if best_a else 0
    for height in _heights(info)[:8]:
        muxed = _muxed_at(info, height)
        silent = _best_video_at(info, height)
        source = muxed or silent
        if not source:
            continue
        if not muxed and not ffmpeg_ok:
            continue
        size = _size(source) + (0 if muxed else best_a_size)
        silent_size = _size(silent) if silent else 0
        width = int(source.get("width") or 0)
        if width and width < height:
            label = "فيديو - %d×%d" % (width, height)
        else:
            label = "فيديو - %dp" % height
        video.append({
            "key": "v-%d" % height,
            "label": label,
            "ext": "mp4",
            "size": _fmt_size(size) if size else None,
            "mb": round(size / 1e6, 1) if size else None,
            # a copy without sound needs a video-only stream to take, or
            # ffmpeg to strip the audio track out of a muxed one
            "mute": bool(silent) or (ffmpeg_ok and bool(muxed)),
            "size_mute": _fmt_size(silent_size) if silent_size else None,
            "mb_mute": round(silent_size / 1e6, 1) if silent_size else None,
        })

    return {
        "title": clean_title(info.get("title") or ""),
        "artist": (info.get("artist") or info.get("uploader") or info.get("channel") or ""),
        "duration": info.get("duration") or 0,
        "thumbnail": info.get("thumbnail") or "",
        "audio": audio,
        "video": video,
        "ffmpeg": ffmpeg_ok,
        "source": info.get("_source") or "",
    }


# ------------------------------------------------------------------ downloads

RANGE_WINDOW = 10 * 1024 * 1024


def _open_ranged(url, headers, start=0):
    """One HTTP range request on the source."""
    head = dict(headers or {})
    head.setdefault("User-Agent", UA)
    head["Range"] = "bytes=%d-%d" % (start, start + RANGE_WINDOW - 1)
    return urlopen(Request(url, headers=head), timeout=45)


def _iter_response(resp, url, headers, start):
    """Yield a response body, then keep going in 10 MB range windows.

    YouTube throttles a plain sequential GET of its CDN to a few tens of KB/s;
    asking for ranges at a time keeps the same download at tens of MB/s.
    """
    while True:
        got = 0
        try:
            while True:
                data = resp.read(CHUNK)
                if not data:
                    break
                got += len(data)
                yield data
            partial = getattr(resp, "status", 200) == 206
        finally:
            try:
                resp.close()
            except Exception:
                pass
        if not partial or got < RANGE_WINDOW:
            return
        start += got
        resp = _open_ranged(url, headers, start)


def _open_stream(url, headers):
    """Open the source now, so a refusal is an error instead of an empty file."""
    base = dict(headers or {})
    base.setdefault("User-Agent", UA)
    try:
        resp = _open_ranged(url, base, 0)
    except HTTPError as exc:
        raise RuntimeError("المصدر رفض الطلب (HTTP %s)" % exc.code)
    except Exception as exc:
        raise RuntimeError("مش قادر أوصل لمصدر الفيديو (%s)" % type(exc).__name__)
    return _iter_response(resp, url, base, 0)


def _iter_ranged(url, headers):
    base = dict(headers or {})
    base.setdefault("User-Agent", UA)
    return _iter_response(_open_ranged(url, base, 0), url, base, 0)


def _serve_direct(fmt, info, base, ext, mime):
    """Stream the format straight from its CDN, or via yt-dlp if that is refused.

    TikTok's CDN answers 403 to a plain HTTPS client whatever the headers say
    (it wants a browser TLS fingerprint), and yt-dlp with impersonation is what
    gets past it. So a refusal falls back to yt-dlp's own downloader.
    """
    try:
        return _open_stream(fmt["url"], fmt.get("http_headers")), base + ext, mime
    except Exception:
        tmp = tempfile.mkdtemp(prefix="sg-", dir="/tmp")
        sub = os.path.join(tmp, "x")
        os.makedirs(sub, exist_ok=True)
        path = _download_with_ytdlp(info.get("_source_url"), fmt.get("format_id") or "best", sub)
        real = os.path.splitext(path)[1].lower() or ext
        return _stream_file(path, tmp), base + real, MIME.get(real, mime)


def _stream_file(path, cleanup=None):
    try:
        with open(path, "rb") as handle:
            while True:
                data = handle.read(CHUNK)
                if not data:
                    break
                yield data
    finally:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)


def _fetch_to_file(fmt, directory, name="part"):
    """Download one format's bytes to a temp file and return the path."""
    target = os.path.join(directory, name + "." + (fmt.get("ext") or "bin"))
    with open(target, "wb") as out:
        for chunk in _iter_ranged(fmt["url"], fmt.get("http_headers")):
            out.write(chunk)
    if os.path.getsize(target) == 0:
        raise RuntimeError("the source returned no bytes")
    return target


def _materialize(src_url, fmt, directory, name):
    """Put one format's bytes on disk, however that format has to be fetched."""
    if _is_direct(fmt) and not fmt.get("fragments"):
        try:
            return _fetch_to_file(fmt, directory, name)
        except Exception:
            pass  # the CDN refused a plain client; yt-dlp impersonates one
    sub = os.path.join(directory, name)
    os.makedirs(sub, exist_ok=True)
    return _download_with_ytdlp(src_url, fmt.get("format_id") or "best", sub)


def _download_with_ytdlp(url, fmt_id, directory):
    opts = _base_opts()
    opts.update({
        "format": fmt_id,
        "outtmpl": os.path.join(directory, "file.%(ext)s"),
    })
    with _ydl(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info.get("entries"):
            info = list(info["entries"])[0]
        try:
            path = ydl.prepare_filename(info)
        except Exception:
            path = None
    if path and os.path.exists(path):
        return path
    files = [os.path.join(directory, f) for f in os.listdir(directory)
             if not f.endswith((".part", ".ytdl"))]
    files = [f for f in files if os.path.isfile(f)]
    if not files:
        raise RuntimeError("the download produced no file")
    return max(files, key=os.path.getsize)


def _run_ffmpeg(args, timeout=45):
    binary = _ffmpeg()
    if not binary:
        raise RuntimeError("ffmpeg is not available on this server")
    proc = subprocess.run([binary, "-y", "-hide_banner", "-loglevel", "error"] + args,
                          capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg failed: %s" % (proc.stderr or b"")[:200])


def _grab_stream(info, mode, option, mute=False):
    """Return (generator, filename, mimetype). Raises on anything impossible."""
    ffmpeg_ok = bool(_ffmpeg())
    base = build_name(info)
    if mode == "video" and mute:
        height = 0
        match = re.match(r"v-(\d+)", option or "")
        if match:
            height = int(match.group(1))
        return _grab_silent_video(info, base, height, ffmpeg_ok)

    if mode == "audio":
        audio = _best_audio(info) if option != "a-low" else _worst_audio(info)
        if audio and option != "a-mp3":
            ext = "." + (audio.get("ext") or "m4a")
            if ext == ".mp4":
                ext = ".m4a"
            mime = MIME.get(ext, "audio/mp4")
            if _is_direct(audio) and not audio.get("fragments"):
                return _serve_direct(audio, info, base, ext, mime)
            tmp = tempfile.mkdtemp(prefix="sg-", dir="/tmp")
            path = _materialize(info.get("_source_url"), audio, tmp, "a")
            return _stream_file(path, tmp), base + ext, mime

        if not ffmpeg_ok:
            raise RuntimeError("no audio-only stream for this link")

        tmp = tempfile.mkdtemp(prefix="sg-", dir="/tmp")
        source = audio
        if not source:
            heights = _heights(info)
            source = _muxed_at(info, heights[0]) if heights else None
        if not source:
            source = max(_muxed(info), key=lambda f: f.get("tbr") or 0) if _muxed(info) else None
        if not source:
            shutil.rmtree(tmp, ignore_errors=True)
            raise RuntimeError("no audio stream for this link")
        if option == "a-mp3":
            src = _materialize(info.get("_source_url"), source, tmp, "src")
            out = os.path.join(tmp, "out.mp3")
            _run_ffmpeg(["-i", src, "-vn", "-c:a", "libmp3lame", "-b:a", "192k", out])
            return _stream_file(out, tmp), base + ".mp3", "audio/mpeg"
        # extract the audio track of a muxed source into m4a
        src = _materialize(info.get("_source_url"), source, tmp, "src")
        out = os.path.join(tmp, "out.m4a")
        try:
            _run_ffmpeg(["-i", src, "-vn", "-c:a", "copy", out])
        except Exception:
            _run_ffmpeg(["-i", src, "-vn", "-c:a", "aac", "-b:a", "160k", out])
        return _stream_file(out, tmp), base + ".m4a", "audio/mp4"

    # video
    height = 0
    match = re.match(r"v-(\d+)", option or "")
    if match:
        height = int(match.group(1))
    muxed = _muxed_at(info, height) if height else None
    if muxed:
        if _is_direct(muxed) and not muxed.get("fragments"):
            return _serve_direct(muxed, info, base + "-%dp" % height, ".mp4", "video/mp4")
        tmp = tempfile.mkdtemp(prefix="sg-", dir="/tmp")
        path = _materialize(info.get("_source_url"), muxed, tmp, "v")
        ext = os.path.splitext(path)[1] or ".mp4"
        return _stream_file(path, tmp), base + "-%dp%s" % (height, ext), MIME.get(ext, "video/mp4")

    video = _best_video_at(info, height) if height else None
    if not video:
        pool = _muxed(info)
        if pool:
            best = max(pool, key=lambda f: (1 if _is_direct(f) else 0,
                                            f.get("height") or 0, f.get("tbr") or 0))
            if _is_direct(best) and not best.get("fragments"):
                return _serve_direct(best, info, base, ".mp4", "video/mp4")
            tmp = tempfile.mkdtemp(prefix="sg-", dir="/tmp")
            path = _materialize(info.get("_source_url"), best, tmp, "v")
            ext = os.path.splitext(path)[1] or ".mp4"
            return _stream_file(path, tmp), base + ext, MIME.get(ext, "video/mp4")
        raise RuntimeError("no video stream for this link")

    if not ffmpeg_ok:
        raise RuntimeError("this quality needs merging, which this server cannot do")

    audio = _best_audio(info)
    tmp = tempfile.mkdtemp(prefix="sg-", dir="/tmp")
    vpath = _materialize(info.get("_source_url"), video, tmp, "v")
    apath = _materialize(info.get("_source_url"), audio, tmp, "a") if audio else None
    ext = ".mp4" if (video.get("ext") == "mp4") else "." + (video.get("ext") or "mp4")
    out = os.path.join(tmp, "out" + ext)
    args = ["-i", vpath]
    if apath:
        args += ["-i", apath]
    args += ["-c", "copy"]
    if ext == ".mp4":
        args += ["-movflags", "+faststart"]
    args += [out]
    _run_ffmpeg(args)
    mime = MIME.get(ext, "video/mp4")
    return _stream_file(out, tmp), base + "-%dp%s" % (height, ext), mime


def _grab_silent_video(info, base, height, ffmpeg_ok):
    """The same quality with no sound at all.

    A video-only stream is already silent, so it is sent as it is, with no
    ffmpeg in the path. When the site only serves a muxed stream at that
    height, its audio track is stripped with a stream copy, so nothing is
    re-encoded.
    """
    video = _best_video_at(info, height) if height else None
    if video:
        ext = "." + (video.get("ext") or "mp4")
        mime = MIME.get(ext, "video/mp4")
        tag = ("%dp" % height if height else "video") + "-بدون-صوت"
        if _is_direct(video) and not video.get("fragments"):
            return _serve_direct(video, info, base + "-" + tag, ext, mime)
        tmp = tempfile.mkdtemp(prefix="sg-", dir="/tmp")
        path = _materialize(info.get("_source_url"), video, tmp, "v")
        real = os.path.splitext(path)[1].lower() or ext
        return _stream_file(path, tmp), base + "-" + tag + real, MIME.get(real, mime)

    muxed = _muxed_at(info, height) if height else None
    if muxed and ffmpeg_ok:
        tmp = tempfile.mkdtemp(prefix="sg-", dir="/tmp")
        try:
            src = _materialize(info.get("_source_url"), muxed, tmp, "src")
            out = os.path.join(tmp, "out.mp4")
            _run_ffmpeg(["-i", src, "-an", "-c:v", "copy", "-movflags", "+faststart", out])
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise RuntimeError("مش قادر أشيل الصوت من الفيديو ده، جرب بالصوت")
        return _stream_file(out, tmp), base + "-%dp-بدون-صوت.mp4" % height, "video/mp4"

    raise RuntimeError("الجودة دي ملهاش نسخة من غير صوت")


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


YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
BLOCKED = ("sign in to confirm", "not a bot", "login_required", "please sign in",
           "use --cookies", "cookies for the authentication")


def is_youtube(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    return any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS)


def _blocked(exc):
    low = str(exc).lower()
    return any(marker in low for marker in BLOCKED)


SAVEFROM = "https://savefrom.net/"


def savefrom_link(url):
    """SaveFrom's documented prefill: the video URL goes straight after the host."""
    return SAVEFROM + url


def handoff_payload(url):
    """YouTube refuses this server's address, so the visitor's browser does it.

    SaveFrom resolves the video on its own side and hands the file to the
    visitor, whose address YouTube has not blocked.
    """
    try:
        meta = _yt_meta(url)
    except Exception:
        meta = {}
    return {
        "handoff": savefrom_link(url),
        "title": (meta.get("title") or "").strip(),
        "thumbnail": (meta.get("thumbnail") or "").strip(),
        "note": "YouTube downloads open on SaveFrom and run in your browser.",
        "url": url,
    }


def _http_get(url, timeout=15):
    req = Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    with urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, "replace")


def _spotify_meta(url):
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
    artist = re.split(r"\s+[-\u2013\u2014]\s+", artist or "")[0]
    artist = re.sub(r"\s+on\s+Apple\s+Music$", "", artist, flags=re.I)
    return artist.strip()


def _generic_meta(url):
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
        if word not in title and (word in cand_title or word in cand_user):
            score -= 2
    return score


SEARCH_SOURCES = (("sc", "soundcloud"), ("yt", "youtube"))


def _search(kind, query, limit=6):
    opts = _base_opts()
    opts.update({"skip_download": True, "ignoreerrors": True, "socket_timeout": 15})
    if kind == "yt":
        opts["extract_flat"] = "in_playlist"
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


def fallback_info(url, mode):
    """Identify a DRM protected track and return the other source's info dict."""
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

    deadline = time.time() + 40
    for query in queries[:2]:
        for kind, _label in SEARCH_SOURCES:
            if time.time() > deadline:
                break
            try:
                candidates = _search(kind, query)
            except Exception:
                continue
            candidates.sort(key=lambda c: (_by_artist(c, artist), _score(c, meta)), reverse=True)
            for candidate in candidates[:2]:
                if _score(candidate, meta) < 2:
                    continue
                try:
                    info = resolve(candidate["url"])
                except Exception:
                    continue
                if mode == "video" and not _heights(info):
                    continue
                info = dict(info)
                info["_source_url"] = candidate["url"]
                info.setdefault("artist", artist)
                if artist and not info.get("artist"):
                    info["artist"] = artist
                if title:
                    info["track"] = title
                    info["title"] = title
                return info
    raise FallbackError("اللينك محمي بـ DRM، وجربت أجيب الأغنية من مصدر تاني ومعرفتش.")


def _yt_artist(author):
    """The channel name without the parts that are not the artist."""
    artist = (author or "").strip()
    low = artist.lower()
    for suffix in (" - topic", " vevo", " official"):
        if low.endswith(suffix):
            artist = artist[: -len(suffix)].strip()
            low = artist.lower()
    return artist


def _noisy(candidate, title):
    """A cover, remix, karaoke or instrumental upload is not the track asked for."""
    low_title = _norm(title)
    for word in NOISE_WORDS:
        if word in low_title:
            continue
        if word in _norm(candidate.get("title")) or word in _norm(candidate.get("uploader")):
            return True
    return False


def _by_artist(candidate, artist):
    """The upload has to come from the artist's own channel, not a cover act."""
    wanted = _norm(artist)
    if not wanted:
        return False
    user = _norm(candidate.get("uploader"))
    if not user:
        return False
    if wanted in user or user in wanted:
        return True
    words = [w for w in wanted.split() if len(w) > 2]
    return bool(words) and all(w in user for w in words)


def _leads_with(candidate, title):
    """The upload is named after this track, not a mash-up that mentions it."""
    want = _norm(title)
    got = _norm(candidate.get("title"))
    if not want or not got:
        return False
    return got.startswith(want) or want.startswith(got)


def _music_like(title, artist, channel, url):
    """Whether the link looks like a track, where a title match alone is enough.

    Without the player API there is no length to compare, so the match has to be
    read off the text: a music channel, or a channel name that repeats the
    artist part of an "Artist - Song" title.
    """
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("music."):
        return True
    low_channel = (channel or "").lower()
    if low_channel.endswith("vevo") or low_channel.endswith("- topic"):
        return True
    head = re.split(r"\s+-\s+", title or "", maxsplit=1)
    if len(head) == 2:
        artist_part, channel_part = _norm(head[0]), _norm(artist)
        if artist_part and channel_part and (artist_part in channel_part or channel_part in artist_part):
            return True
    return False


def _yt_meta(url):
    """Title and channel from YouTube's oembed, which is not behind the bot check."""
    meta = {"title": "", "artist": "", "duration": 0}
    try:
        data = json.loads(_http_get("https://www.youtube.com/oembed?url=%s&format=json"
                                    % quote(url, safe="")))
    except Exception:
        return meta
    meta["title"] = clean_title(data.get("title") or "")
    meta["channel"] = (data.get("author_name") or "").strip()
    meta["artist"] = _yt_artist(meta["channel"])
    meta["thumbnail"] = (data.get("thumbnail_url") or "").strip()
    return meta


def youtube_fallback(url, mode):
    """The same track from SoundCloud, because YouTube refuses this server.

    YouTube answers the player API for a datacenter IP with LOGIN_REQUIRED
    ("Sign in to confirm you're not a bot") for every player client, so the
    video's own audio cannot be fetched from here. Its search and oembed still
    answer, and SoundCloud carries the same recordings, so the track is
    identified from the link and taken from there.
    """
    meta = _yt_meta(url)
    title = (meta.get("title") or "").strip()
    artist = (meta.get("artist") or "").strip()
    if not title or not artist:
        raise FallbackError("يوتيوب رافض السيرفر ده، ومعرفتش أطلع اسم الفيديو أو القناة.")
    music = _music_like(title, artist, meta.get("channel") or "", url)
    need = 6.0 if music else 8.0
    queries = []
    if artist and title:
        queries.append("%s %s" % (artist, title))
    if title:
        queries.append(title)
    for query in queries[:2]:
        try:
            candidates = _search("sc", query)
        except Exception:
            continue
        candidates.sort(key=lambda c: _score(c, meta), reverse=True)
        for candidate in candidates[:5]:
            if _score(candidate, meta) < need or _noisy(candidate, title):
                continue
            if not _leads_with(candidate, title):
                continue
            try:
                info = resolve(candidate["url"])
            except Exception:
                continue
            if mode == "video" and not _heights(info):
                continue
            # the track's own tags can still say cover or instrumental
            if (_noisy({"title": info.get("title") or "", "uploader": info.get("uploader") or ""}, title)
                    or _noisy({"title": "", "uploader": info.get("artist") or ""}, title)):
                continue
            info = dict(info)
            info["_source_url"] = candidate["url"]
            info["_source"] = "soundcloud"
            if title:
                info["track"] = title
            if artist and not info.get("artist"):
                info["artist"] = artist
            return info
    if mode == "video":
        raise FallbackError("يوتيوب رافض السيرفر ده، ومفيش نسخة فيديو من مصدر تاني. جرب تبويب الصوت.")
    raise FallbackError("يوتيوب رافض السيرفر ده، وملقيتش الأغنية دي على مصدر تاني.")


def source_info(url, mode="audio"):
    """The info to build options from, plus whether it came from another source."""
    key = ("fallback", url, mode)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1], True
    if is_drm_url(url):
        info = fallback_info(url, mode)
        _CACHE[key] = (time.time(), info)
        return info, True
    try:
        return resolve(url), False
    except Exception as exc:
        if "drm" in str(exc).lower():
            info = fallback_info(url, mode)
            _CACHE[key] = (time.time(), info)
            return info, True
        if is_youtube(url) and _blocked(exc):
            info = youtube_fallback(url, mode)
            _CACHE[key] = (time.time(), info)
            return info, True
        raise


# ---------------------------------------------------------------------- errors

def friendly_error(exc):
    msg = str(exc) or exc.__class__.__name__
    low = msg.lower()
    if "drm" in low:
        return "اللينك محمي بـ DRM، وجربت أجيب الأغنية من مصدر تاني ومعرفتش."
    if "unsupported url" in low:
        return "اللينك مش مدعوم. حط لينك فيديو أو أغنية."
    if "private" in low:
        return "الفيديو ده خاص، مش هينفع أنزله."
    if "unavailable" in low or "not available" in low:
        return "الفيديو مش متاح (ممكن يكون اتحذف أو محجوب على السيرفر)."
    if "login" in low or "cookies" in low or "sign in" in low or "bot" in low:
        return "الموقع رفض الطلب من السيرفر (بيطلب تسجيل دخول)."
    if "timed out" in low or "timeout" in low:
        return "التنزيل خد وقت أطول من المسموح. جرب جودة أقل."
    return "حصل خطأ أثناء التنزيل: %s" % msg[:280]


# ------------------------------------------------------------------------ WSGI

def _json_response(start_response, code, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    start_response("%d %s" % (code, "OK" if code == 200 else "Bad Request"), [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ])
    return [body]


def _text(start_response, code, text, ctype="text/plain; charset=utf-8"):
    body = text.encode("utf-8")
    start_response("%d %s" % (code, "OK"), [
        ("Content-Type", ctype),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ])
    return [body]


PROBE_HOSTS = ("savefrom.net", "googlevideo.com", "ipify.org", "youtube.com",
               "ytimg.com", "ggpht.com", "googleusercontent.com")


def _probe_host_ok(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in PROBE_HOSTS)


def _probe(start_response, environ, blob):
    """Temporary diagnostic: replay a few requests from this deployment."""
    import base64
    try:
        spec = json.loads(base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4)).decode("utf-8"))
    except Exception as exc:
        return _json_response(start_response, 400, {"error": "bad spec: %s" % exc})
    from curl_cffi import requests as creq
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
    out = {"region": environ.get("HTTP_X_VERCEL_ID", ""), "steps": []}
    try:
        r = creq.get("https://api.ipify.org?format=json", timeout=10, impersonate="chrome")
        out["egress_ip"] = r.text.strip()
    except Exception as exc:
        out["egress_ip"] = "error: %s" % exc
    for step in (spec.get("steps") or [])[:6]:
        target = str(step.get("url") or step.get("download") or "")
        item = {"id": step.get("id") or "", "url": target}
        t0 = time.time()
        if not _probe_host_ok(target):
            item["error"] = "host not allowed"
            out["steps"].append(item)
            continue
        try:
            if step.get("download"):
                headers = {"User-Agent": ua, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
                headers.update({str(k): str(v) for k, v in (step.get("headers") or {}).items()})
                resp = creq.get(target, timeout=45, impersonate="chrome", headers=headers,
                                allow_redirects=True, stream=True)
                item["status"] = resp.status_code
                item["final_url"] = str(resp.url)
                item["ctype"] = resp.headers.get("content-type", "")
                limit = int(step.get("max") or 4 * 1024 * 1024)
                n = 0
                head = b""
                for chunk in resp.iter_content(65536):
                    if not chunk:
                        continue
                    if not head:
                        head = chunk[:64]
                    n += len(chunk)
                    if n >= limit:
                        break
                try:
                    resp.close()
                except Exception:
                    pass
                item["bytes"] = n
                item["head_hex"] = head.hex()
                item["head_ascii"] = "".join(chr(b) if 32 <= b < 127 else "." for b in head)
            else:
                method = str(step.get("method") or "GET").upper()
                headers = {"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"}
                headers.update({str(k): str(v) for k, v in (step.get("headers") or {}).items()})
                kwargs = {"timeout": 30, "impersonate": "chrome", "headers": headers,
                          "allow_redirects": bool(step.get("follow", True))}
                if method == "POST" and step.get("form"):
                    kwargs["data"] = {str(k): str(v) for k, v in step["form"].items()}
                resp = creq.request(method, target, **kwargs)
                body = resp.content
                item["status"] = resp.status_code
                item["final_url"] = str(resp.url)
                item["ctype"] = resp.headers.get("content-type", "")
                item["length"] = len(body)
                text = body.decode("utf-8", "replace")
                if step.get("full") and len(text) <= 400000:
                    item["body"] = text
                elif step.get("regex"):
                    try:
                        hits = re.findall(str(step["regex"]), text)[:30]
                        item["hits"] = [h if isinstance(h, str) else " | ".join(h) for h in hits]
                    except Exception as exc:
                        item["hits"] = ["regex error: %s" % exc]
                    item["head"] = text[:1000]
                else:
                    item["head"] = text[:3000]
        except Exception as exc:
            item["error"] = "%s: %s" % (type(exc).__name__, exc)
        item["ms"] = int((time.time() - t0) * 1000)
        out["steps"].append(item)
    return _json_response(start_response, 200, out)


def _selftest(start_response, size):
    """Stream `size` zero bytes: measures the real response ceiling."""
    size = max(1, min(size, 400 * 1000 * 1000))

    def body():
        block = b"\0" * CHUNK
        left = size
        while left > 0:
            piece = block if left >= CHUNK else block[:left]
            left -= len(piece)
            yield piece

    start_response("200 OK", [
        ("Content-Type", "application/octet-stream"),
        ("Cache-Control", "no-store"),
        ("X-Selftest-Bytes", str(size)),
    ])
    return body()


def app(environ, start_response):
    path = environ.get("PATH_INFO", "/")
    method = environ.get("REQUEST_METHOD", "GET").upper()

    if path == "/api/health":
        return _text(start_response, 200, "ok")

    if path not in ("/api/audio", "/api/media"):
        return _text(start_response, 404, "not found")

    if method == "GET":
        query = environ.get("QUERY_STRING", "")
        probe_match = re.search(r"probe=([A-Za-z0-9_\-]+)", query)
        if probe_match:
            return _probe(start_response, environ, probe_match.group(1))
        match = re.search(r"selftest=(\d+)", query)
        if match:
            return _selftest(start_response, int(match.group(1)))
        return _text(start_response, 405, "use POST")

    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length <= 0 or length > MAX_BODY:
        return _json_response(start_response, 400, {"error": "طلب غير صالح"})
    try:
        payload = json.loads(environ["wsgi.input"].read(length) or b"{}")
        url = str(payload.get("url") or "").strip()
    except Exception:
        return _json_response(start_response, 400, {"error": "طلب غير صالح"})
    if not url.lower().startswith(("http://", "https://")):
        return _json_response(start_response, 400, {"error": "حط لينك كامل يبدأ بـ http"})

    action = str(payload.get("action") or "download").lower()
    mode = str(payload.get("mode") or "audio").lower()
    if mode not in ("audio", "video"):
        mode = "audio"
    option = str(payload.get("option") or "").strip()
    mute = bool(payload.get("mute")) and mode == "video"

    if is_youtube(url):
        return _json_response(start_response, 200, handoff_payload(url))

    if action == "formats":
        try:
            info, fell_back = source_info(url, mode)
        except FallbackError as exc:
            return _json_response(start_response, 400, {"error": str(exc)})
        except Exception as exc:
            return _json_response(start_response, 400, {"error": friendly_error(exc)})
        options = build_options(info)
        options["fallback"] = fell_back
        options["url"] = url
        if options["source"] == "soundcloud" and is_youtube(url):
            options["note"] = ("YouTube is blocking this server, so the same track "
                               "comes from SoundCloud.")
        return _json_response(start_response, 200, options)

    try:
        info, fell_back = source_info(url, mode)
        if not option:
            option = "a-high" if mode == "audio" else ("v-%d" % _heights(info)[0] if _heights(info) else "")
        stream, filename, mime = _grab_stream(info, mode, option, mute)
    except FallbackError as exc:
        return _json_response(start_response, 400, {"error": str(exc)})
    except Exception as exc:
        return _json_response(start_response, 400, {"error": friendly_error(exc)})

    ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)
    ascii_name = re.sub(r"_{2,}", "_", ascii_name).strip("_") or "media"
    headers = [
        ("Content-Type", mime),
        ("Content-Disposition", "attachment; filename=\"%s\"; filename*=UTF-8''%s"
                                % (ascii_name, quote(filename))),
        ("Cache-Control", "no-store"),
        ("X-Accel-Buffering", "no"),
    ]
    if fell_back:
        headers.append(("X-Sound-Fallback", "1"))
    if info.get("_source"):
        headers.append(("X-Sound-Source", info["_source"]))
    start_response("200 OK", headers)
    return stream
