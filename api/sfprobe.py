"""Temporary diagnostic: what SaveFrom answers from this deployment's region.

Not part of the app. Fetches two fixed SaveFrom URLs and returns status,
content type, size and the first bytes, so the answer comes from the same
machine that serves /api/audio.
"""

import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TARGETS = (
    "https://en1.savefrom.net/",
    "https://en.savefrom.net/1-second-downloading.php",
)


def fetch(url):
    req = Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urlopen(req, timeout=20) as resp:
            body = resp.read(600)
            return {
                "url": url,
                "status": resp.status,
                "final_url": resp.geturl(),
                "content_type": resp.headers.get("content-type"),
                "bytes_read": len(body),
                "head": body.decode("utf-8", "replace")[:400],
            }
    except HTTPError as exc:
        return {"url": url, "status": exc.code, "error": str(exc)[:200]}
    except Exception as exc:
        return {"url": url, "status": None, "error": repr(exc)[:200]}


def app(environ, start_response):
    payload = {
        "region": os.environ.get("VERCEL_REGION"),
        "results": [fetch(u) for u in TARGETS],
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    start_response("200 OK", [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ])
    return [body]
