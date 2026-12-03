"""Pixabay stock video footage (fallback when Pexels is unavailable).

PIXABAY_API_KEY workspace secret. Pixabay Content License: free to
use, no attribution required; credits are recorded in the render log
anyway. Pexels stays the first choice when its key is bound; this
module exposes the same interface as pexels_client.
"""
import os

import requests

SEARCH_URL = "https://pixabay.com/api/videos/"


def credentials_available():
    return bool(os.environ.get("PIXABAY_API_KEY", "").strip())


def search_videos(query, per_page=40):
    """Search videos; return list of best available MP4s (tallest

    variant, capped at 1080p — Sigurd, 03.12.2026: use the highest
    quality possible, never the smallest).

    `tags` is included so callers can verify the clip actually matches
    the search intent (Pixabay's fuzzy search returns clips from other
    countries; see collect_clips require_tags).
    """
    r = requests.get(
        SEARCH_URL,
        params={
            "key": os.environ["PIXABAY_API_KEY"].strip(),
            "q": query,
            "per_page": per_page,
            "video_type": "film",
            "safesearch": "true",
        },
        timeout=60,
    )
    r.raise_for_status()
    out = []
    for v in r.json().get("hits", []):
        variants = []
        for variant in (v.get("videos") or {}).values():
            url = variant.get("url") or ""
            if url.endswith(".mp4") and (variant.get("height") or 0) >= 720:
                variants.append(variant)
        if not variants:
            continue
        capped = [v for v in variants if (v.get("height") or 0) <= 1080]
        f = sorted(capped or variants, key=lambda x: x.get("height") or 0)[-1]
        out.append({
            "id": v["id"],
            "url": f["url"],
            "width": f.get("width"),
            "height": f.get("height"),
            "duration": float(v.get("duration") or 0),
            "user": v.get("user") or "",
            "tags": v.get("tags") or "",
        })
    return out


def download(url, dest):
    with requests.get(url, stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1024 * 1024):
                if chunk:
                    f.write(chunk)
    return dest
