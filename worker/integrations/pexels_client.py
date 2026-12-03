"""Pexels stock video footage.

PEXELS_API_KEY workspace secret. Pexels license: free to use, no
attribution required; credits are recorded in the render log anyway.
"""
import os

import requests

SEARCH_URL = "https://api.pexels.com/videos/search"


def credentials_available():
    return bool(os.environ.get("PEXELS_API_KEY", "").strip())


def _headers():
    return {"Authorization": os.environ["PEXELS_API_KEY"].strip()}


def search_videos(query, per_page=20):
    """Search landscape videos; return list of best available MP4s

    (tallest variant, capped at 1080p — Sigurd, 03.12.2026: use the
    highest quality possible, never the smallest)."""
    r = requests.get(
        SEARCH_URL,
        params={
            "query": query,
            "per_page": per_page,
            "orientation": "landscape",
        },
        headers=_headers(),
        timeout=60,
    )
    r.raise_for_status()
    out = []
    for v in r.json().get("videos", []):
        files = [
            f for f in v.get("video_files", [])
            if f.get("file_type") == "video/mp4"
            and (f.get("height") or 0) >= 720
        ]
        if not files:
            continue
        capped = [f for f in files if (f.get("height") or 0) <= 1080]
        f = sorted(capped or files, key=lambda x: x.get("height") or 0)[-1]
        out.append({
            "id": v["id"],
            "url": f["link"],
            "width": f.get("width"),
            "height": f.get("height"),
            "duration": float(v.get("duration") or 0),
            "user": (v.get("user") or {}).get("name", ""),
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
