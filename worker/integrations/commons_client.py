"""Wikimedia Commons: anthem audio info + download.

Only freely licensed files exist on Commons, so everything fetched
here is publishable; license and author are surfaced to the render
log and the YouTube description.

01.12 fix: the first 7-day-buffer refill died on a transient HTTP 429
from upload.wikimedia.org and skipped the whole day's schedule. All
HTTP requests now retry with exponential backoff, honouring
Retry-After, so a single rate-limit bounce no longer aborts an anthem
render.
"""
import re
import time

import requests

API = "https://commons.wikimedia.org/w/api.php"
UA = {"User-Agent": "EE-Music-video-pipeline/1.2 (contact: lyngvaldarnegard@gmail.com)"}

MAX_ATTEMPTS = 6
RETRY_STATUS = {403, 429, 500, 502, 503, 504}

_TAG_RE = re.compile(r"<[^>]+")


def _strip_html(value):
    text = _TAG_RE.sub("", value or "")
    # Commons extmetadata often carries stray angle-bracket junk such
    # as ">>Composition: X> >Performance: Y>>". YouTube rejects
    # descriptions containing raw < or > (invalidDescription, seen
    # live 01.12 on the Germany anthem), so strip them everywhere.
    text = text.replace("<", " ").replace(">", " ")
    return " ".join(text.split()).strip()


def _sleep_seconds(attempt, headers):
    """Retry-After when the server sends one, else exponential backoff."""
    retry_after = 0
    try:
        retry_after = int((headers or {}).get("Retry-After") or 0)
    except (TypeError, ValueError):
        retry_after = 0
    return min(max(retry_after, 2 ** attempt), 60)


def _request(method, url, timeout, stream=False, params=None):
    """HTTP request with retry on throttling/server errors.

    Retries 403/429/5xx with backoff (2, 4, 8, 16, 32 s, capped at
    60 s, Retry-After honoured). Raises requests.HTTPError when every
    attempt fails.
    """
    last_status = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        r = requests.request(method, url, headers=UA, timeout=timeout,
                             stream=stream, params=params)
        if r.status_code not in RETRY_STATUS:
            return r
        if stream:
            r.close()
        last_status = r.status_code
        if attempt < MAX_ATTEMPTS:
            time.sleep(_sleep_seconds(attempt, r.headers))
    raise requests.HTTPError(
        "status %s after %d attempts: %s" % (last_status, MAX_ATTEMPTS, url))


def _api(params):
    params = dict(params)
    params["format"] = "json"
    r = _request("GET", API, timeout=60, params=params)
    r.raise_for_status()
    return r.json()


def get_audio_info(file_title):
    """Fetch url/mime/size/license/artist/duration for a Commons file."""
    data = _api({
        "action": "query",
        "titles": file_title,
        "prop": "imageinfo",
        "iiprop": "url|size|mime|duration|extmetadata",
    })
    pages = data["query"]["pages"]
    page = next(iter(pages.values()))
    infos = page.get("imageinfo") or []
    if not infos:
        raise RuntimeError("Commons file not found: %s" % file_title)
    ii = infos[0]
    em = ii.get("extmetadata") or {}

    def meta(key):
        return _strip_html((em.get(key) or {}).get("value", ""))

    return {
        "title": file_title,
        "url": ii["url"],
        "mime": ii.get("mime", ""),
        "size": ii.get("size", 0),
        "license": meta("LicenseShortName"),
        "artist": meta("Artist"),
        "credit": meta("Credit"),
        "duration_seconds": float(ii.get("duration") or 0),
    }


def download(url, dest):
    r = _request("GET", url, timeout=300, stream=True)
    try:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1024 * 1024):
                if chunk:
                    f.write(chunk)
    finally:
        r.close()
    return dest
