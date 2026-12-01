"""YouTube uploader for the worker container.

OAuth refresh token of the channel owner, via the YOUTUBE_* secrets.
Resumable, chunked upload of the finished MP4. Quota failures raise
QuotaExceeded so the caller can retry on a later run without failing
the whole render (the Drive copy is already safe by then).
"""
import json
import os
import time

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession

YT_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
CHUNK = 64 * 1024 * 1024


class QuotaExceeded(RuntimeError):
    pass


class YouTubeError(RuntimeError):
    pass


def credentials_available() -> bool:
    return all(
        os.environ.get(k, "").strip()
        for k in (
            "YOUTUBE_REFRESH_TOKEN",
            "YOUTUBE_CLIENT_ID",
            "YOUTUBE_CLIENT_SECRET",
        )
    )


def _creds():
    creds = Credentials(
        token=None,
        refresh_token=os.environ["YOUTUBE_REFRESH_TOKEN"].strip(),
        client_id=os.environ["YOUTUBE_CLIENT_ID"].strip(),
        client_secret=os.environ["YOUTUBE_CLIENT_SECRET"].strip(),
        token_uri="https://oauth2.googleapis.com/token",
        scopes=[YT_SCOPE],
    )
    return AuthorizedSession(creds)


class YouTubeUploader:
    def __init__(self):
        self.session = _creds()

    def upload_video(self, path, title, description, tags,
                     category_id="10", privacy="public"):
        total = os.path.getsize(path)
        metadata = {
            "snippet": {
                "title": title,
                "description": description,
                "tags": tags,
                "categoryId": category_id,
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        }
        r = self.session.post(
            UPLOAD_URL,
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(total),
            },
            json=metadata,
            timeout=120,
        )
        if r.status_code in (403, 400):
            body = r.json() if r.text.startswith("{") else {}
            reason = _error_reason(body)
            if reason == "quotaExceeded":
                raise QuotaExceeded("YouTube upload quota exceeded")
            raise YouTubeError("init failed: %s %s" % (r.status_code, r.text[:400]))
        if r.status_code not in (200, 201):
            raise YouTubeError("init failed: %s %s" % (r.status_code, r.text[:400]))
        uri = r.headers["Location"]

        with open(path, "rb") as f:
            start = 0
            attempt = 0
            while True:
                f.seek(start)
                chunk = f.read(CHUNK)
                if not chunk and start > 0:
                    break
                end = start + len(chunk) - 1
                headers = {"Content-Range": "bytes %d-%d/%d" % (start, end, total)}
                if chunk:
                    headers["Content-Type"] = "video/mp4"
                try:
                    rr = self.session.put(uri, data=chunk, headers=headers, timeout=1200)
                except Exception:
                    attempt += 1
                    if attempt > 5:
                        raise
                    time.sleep(5 * attempt)
                    continue
                if rr.status_code in (200, 201):
                    return rr.json()
                if rr.status_code == 308:
                    rng = rr.headers.get("Range", "")
                    if rng.startswith("bytes=0-"):
                        start = int(rng.split("-")[1]) + 1
                    elif chunk:
                        start = end + 1
                    continue
                if rr.status_code == 403:
                    body = rr.json() if rr.text.startswith("{") else {}
                    if _error_reason(body) == "quotaExceeded":
                        raise QuotaExceeded("YouTube upload quota exceeded")
                raise YouTubeError(
                    "upload failed: %s %s" % (rr.status_code, rr.text[:400])
                )
        raise YouTubeError("upload ended without a final response")


def _error_reason(body):
    try:
        return body["error"]["errors"][0]["reason"]
    except Exception:
        return ""


def describe_error(exc) -> str:
    if isinstance(exc, QuotaExceeded):
        return "quota_exceeded"
    return "error: %s" % exc
