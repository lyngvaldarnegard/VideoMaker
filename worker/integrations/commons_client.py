"""Wikimedia Commons: anthem audio info + download.

Only freely licensed files exist on Commons, so everything fetched
here is publishable; license and author are surfaced to the render
log and the YouTube description.
"""
import re

import requests

API = "https://commons.wikimedia.org/w/api.php"
UA = {"User-Agent": "EE-Music-video-pipeline/1.0 (managed workflow)"}

_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(value):
    text = _TAG_RE.sub("", value or "")
    return " ".join(text.split()).strip()


def _api(params):
    params = dict(params)
    params["format"] = "json"
    r = requests.get(API, params=params, headers=UA, timeout=60)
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
    with requests.get(url, stream=True, headers=UA, timeout=300) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1024 * 1024):
                if chunk:
                    f.write(chunk)
    return dest
