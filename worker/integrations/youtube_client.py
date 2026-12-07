"""YouTube uploader for the worker container.

OAuth refresh token of the channel owner. Primary source: the workspace
secrets YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / YOUTUBE_REFRESH_TOKEN.

Sigurd, 07.12.2026 (reschedule, EGEN app = deployment ai-music-resched):
the workspace secret may still hold the OLD 01.12 token (youtube.upload
scope only), which gets invalid_scope on videos.update / channels.list.
The fasit is the 02.12.2026 re-consent (full youtube scope), stored in
Drive as yt_oauth_ee_2026-12-02.json in the AI Music root (SA-shared),
copied from «EE Music — credentials». _load_youtube_env_from_drive()
loads client_id / client_secret / refresh_token from there (fallback:
parse «EE Music — credentials» directly) and overrides the env vars.
Falls back to env vars if neither is readable. Granted scopes are
logged once via tokeninfo (never the token itself).

Playlists need youtube.force-ssl; uploads stay on youtube.upload.
Reschedule calls (videos.list / videos.update part=status) use the plain
"youtube" scope via _full_call, NOT force-ssl.
"""
import json
import os
import re
import tempfile
import time

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import AuthorizedSession

YT_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
YT_FULL_SCOPE = "https://www.googleapis.com/auth/youtube"
PLAYLIST_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
# SA-shared OAuth set (02.12 full-youtube-scope re-consent) in AI Music root.
YT_OAUTH_FILE_ID = "1h7QPmpusQy3G78eRcHwP_L832nSES_Tj"
# «EE Music — credentials» in Drive (fasit per Sigurds creds-regel).
CREDS_DOC_ID = "1_zh4bvnkahM2tWEOKl5pSABG8CGeO7fcyEpW_Xk0AaI"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
PLAYLISTS_URL = "https://www.googleapis.com/youtube/v3/playlists"
PLAYLIST_ITEMS_URL = "https://www.googleapis.com/youtube/v3/playlistItems"
THUMBNAILS_URL = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
CHUNK = 64 * 1024 * 1024


class QuotaExceeded(RuntimeError):
    pass


class YouTubeError(RuntimeError):
    pass


class PlaylistScopeMissing(RuntimeError):
    pass


def _drive_text(file_id):
    from worker.integrations.drive_client import DriveClient, API

    drive = DriveClient()
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".txt")
    tmp.close()
    try:
        try:
            drive.download_file(file_id, tmp.name)
            with open(tmp.name, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        except Exception:
            # Google Docs need the export endpoint, not alt=media
            r = drive.session.get(
                "%s/files/%s/export" % (API, file_id),
                params={"mediaType": "text/plain"}, timeout=120,
            )
            r.raise_for_status()
            return r.text
    finally:
        try:
            os.unlink(tmp.name)
        except Exception:
            pass


def _debug_scopes(source):
    """Log the granted scopes of the current refresh token (never the
    token itself) so scope problems are diagnosable from runtime logs."""
    try:
        import requests

        r = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": os.environ["YOUTUBE_CLIENT_ID"].strip(),
                "client_secret": os.environ["YOUTUBE_CLIENT_SECRET"].strip(),
                "refresh_token": os.environ["YOUTUBE_REFRESH_TOKEN"].strip(),
                "grant_type": "refresh_token",
            },
            timeout=30,
        )
        at = None
        try:
            at = r.json().get("access_token")
        except Exception:
            pass
        if not at:
            print("yt_creds source=%s refresh_failed=%s" % (source, r.text[:200]))
            return ""
        ti = requests.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"access_token": at}, timeout=30,
        ).json()
        print("yt_creds source=%s granted_scopes=%s" % (source, ti.get("scope")))
        return ti.get("scope") or ""
    except Exception as exc:
        print("yt_creds source=%s tokeninfo_error=%r" % (source, exc))
        return ""


def _load_youtube_env_from_drive():
    """Override YOUTUBE_* env vars from Drive (02.12 full-youtube set).

    Returns True when a Drive source was loaded. Never raises."""
    # 1) dedicated SA-shared OAuth file in the AI Music root
    try:
        data = json.loads(_drive_text(YT_OAUTH_FILE_ID))
        cid = (data.get("client_id") or "").strip()
        csec = (data.get("client_secret") or "").strip()
        tok = (data.get("refresh_token") or "").strip()
        if cid and csec and tok:
            os.environ["YOUTUBE_CLIENT_ID"] = cid
            os.environ["YOUTUBE_CLIENT_SECRET"] = csec
            os.environ["YOUTUBE_REFRESH_TOKEN"] = tok
            _debug_scopes("yt_oauth_ee_2026-12-02.json")
            return True
    except Exception:
        pass
    # 2) parse «EE Music — credentials» (02.12 section) directly
    try:
        doc = _drive_text(CREDS_DOC_ID)
        m_id = re.search(r"(13035602047-[A-Za-z0-9_-]+)", doc)
        secret = None
        lines = doc.splitlines()
        for i, ln in enumerate(lines):
            if "client_secret_2" in ln and "USE THIS ONE" in ln:
                for j in range(i + 1, min(i + 4, len(lines))):
                    m2 = re.search(r"(GOCSPX-[A-Za-z0-9_-]+)", lines[j])
                    if m2:
                        secret = m2.group(1)
                        break
                break
        token = None
        idx = doc.find("YouTube refresh token (UPDATED 02.12.2026")
        if idx >= 0:
            m3 = re.search(r"(1//[A-Za-z0-9_-]+)", doc[idx:])
            if m3:
                token = m3.group(1)
        if m_id and secret and token:
            os.environ["YOUTUBE_CLIENT_ID"] = m_id.group(1)
            os.environ["YOUTUBE_CLIENT_SECRET"] = secret
            os.environ["YOUTUBE_REFRESH_TOKEN"] = token
            _debug_scopes("EE Music — credentials 02.12")
            return True
    except Exception:
        pass
    return False


def credentials_available() -> bool:
    return all(
        os.environ.get(k, "").strip()
        for k in (
            "YOUTUBE_REFRESH_TOKEN",
            "YOUTUBE_CLIENT_ID",
            "YOUTUBE_CLIENT_SECRET",
        )
    )


def _creds(scopes):
    creds = Credentials(
        token=None,
        refresh_token=os.environ["YOUTUBE_REFRESH_TOKEN"].strip(),
        client_id=os.environ["YOUTUBE_CLIENT_ID"].strip(),
        client_secret=os.environ["YOUTUBE_CLIENT_SECRET"].strip(),
        token_uri="https://oauth2.googleapis.com/token",
        scopes=scopes,
    )
    return AuthorizedSession(creds)


class YouTubeUploader:
    def __init__(self):
        _load_youtube_env_from_drive()
        # 07.12.2026 fix: the 02.12 Drive OAuth set holds the FULL "youtube"
        # scope; refreshing it with only youtube.upload fails invalid_scope
        # (Google does not narrow scopes on refresh) — that broke every
        # upload since the resched token swap. Use the full scope for the
        # upload session when granted, else youtube.upload.
        granted = _debug_scopes("upload-session") or ""
        if "https://www.googleapis.com/auth/youtube" in granted.split():
            self.session = _creds([YT_FULL_SCOPE])
        else:
            self.session = _creds([YT_SCOPE])
        self._playlist_session = None
        self._full_sess = None

    # ------------------------------------------------------------- uploads

    def upload_video(self, path, title, description, tags,
                     category_id="10", privacy="public", publish_at=None):
        total = os.path.getsize(path)
        status = {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        }
        if publish_at:
            status["privacyStatus"] = "private"
            status["publishAt"] = publish_at
        metadata = {
            "snippet": {
                "title": title,
                "description": description,
                "tags": tags,
                "categoryId": category_id,
            },
            "status": status,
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

    # ----------------------------------------------------------- playlists

    def _pl_session(self):
        if self._playlist_session is None:
            self._playlist_session = _creds([PLAYLIST_SCOPE])
        return self._playlist_session

    # --------------------------------------- youtube-scope (non-force-ssl)

    def _full_call(self, method, url, **kwargs):
        """videos.list / videos.update / channels.list with the plain
        "youtube" scope (granted 02.12). No force-ssl needed."""
        from google.auth.exceptions import RefreshError

        if self._full_sess is None:
            self._full_sess = _creds([YT_FULL_SCOPE])
        try:
            r = self._full_sess.request(method, url, **kwargs)
        except RefreshError as exc:
            raise YouTubeError(
                "youtube-scope call failed, the refresh token must be "
                "re-consented with the youtube scope (%s)" % exc
            )
        if r.status_code in (200, 201):
            return r.json()
        raise YouTubeError(
            "youtube call failed: %s %s" % (r.status_code, r.text[:400])
        )

    # ------------------------------------------------- scheduled listing
    def list_scheduled_videos(self):
        """List this channel's uploads with privacy + publishAt.

        YouTube itself is the source of truth for which 12:00 Oslo slots
        are taken. Plain youtube scope: channels.list(mine) -> uploads
        playlist -> playlistItems -> videos.list(part=status,snippet).
        Returns [{video_id, title, privacy_status, publish_at}].
        """
        base = "https://www.googleapis.com/youtube/v3"
        ch = self._full_call("GET", base + "/channels",
                             params={"part": "contentDetails", "mine": "true"})
        uploads = None
        for item in ch.get("items", []):
            uploads = ((item.get("contentDetails") or {})
                       .get("relatedPlaylists", {}).get("uploads"))
        if not uploads:
            return []
        ids = []
        page = None
        while True:
            params = {"part": "contentDetails", "playlistId": uploads,
                      "maxResults": 50}
            if page:
                params["pageToken"] = page
            pl = self._full_call("GET", base + "/playlistItems", params=params)
            for it in pl.get("items", []):
                vid = (it.get("contentDetails") or {}).get("videoId")
                if vid:
                    ids.append(vid)
            page = pl.get("nextPageToken")
            if not page:
                break
        out = []
        for i in range(0, len(ids), 50):
            chunk = ",".join(ids[i:i + 50])
            vids = self._full_call("GET", base + "/videos",
                                   params={"part": "status,snippet", "id": chunk,
                                           "maxResults": 50})
            for v in vids.get("items", []):
                st = v.get("status") or {}
                out.append({
                    "video_id": v.get("id"),
                    "title": (v.get("snippet") or {}).get("title"),
                    "privacy_status": st.get("privacyStatus"),
                    "publish_at": st.get("publishAt"),
                })
        return out

    def set_publish_at(self, video_id, publish_at):
        """Set or change publishAt on an existing private video.

        Sigurd, 07.12.2026 (reschedule mode): videos.update part=status
        through the plain youtube scope (no force-ssl needed).
        publish_at is ISO 8601 UTC ("Z").
        """
        base = "https://www.googleapis.com/youtube/v3"
        return self._full_call(
            "PUT", base + "/videos",
            params={"part": "status"},
            json={"id": video_id,
                  "status": {"privacyStatus": "private",
                             "publishAt": publish_at}},
        )

    def _pl_call(self, method, url, **kwargs):
        from google.auth.exceptions import RefreshError

        try:
            r = self._pl_session().request(method, url, **kwargs)
        except RefreshError as exc:
            raise PlaylistScopeMissing(
                "the YouTube refresh token must be re-consented with "
                "the youtube.force-ssl scope (%s)" % exc
            )
        if r.status_code in (200, 201):
            return r.json()
        reason = ""
        try:
            reason = r.json()["error"]["errors"][0]["reason"]
        except Exception:
            pass
        if r.status_code in (400, 401, 403) and reason in (
            "insufficientPermissions", "insufficientAccess",
            "unauthorized", "accessNotConfigured",
        ):
            raise PlaylistScopeMissing(
                "playlist call failed (%s %s): the YouTube refresh "
                "token must be re-consented with the "
                "youtube.force-ssl scope" % (r.status_code, reason)
            )
        raise YouTubeError(
            "playlist call failed: %s %s" % (r.status_code, r.text[:400])
        )

    def ensure_playlist(self, title):
        """Find the channel playlist with this exact title, or create it."""
        title_norm = title.strip().lower()
        page_token = ""
        while True:
            body = self._pl_call(
                "GET", PLAYLISTS_URL,
                params={"part": "snippet", "mine": "true",
                        "maxResults": 50, "pageToken": page_token},
                timeout=60,
            )
            for pl in body.get("items", []):
                if (pl.get("snippet", {}).get("title") or "").strip().lower() == title_norm:
                    return pl["id"]
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        body = self._pl_call(
            "POST", PLAYLISTS_URL,
            params={"part": "snippet,status"},
            json={
                "snippet": {
                    "title": title,
                    "description": (
                        "National anthems and songs related to %s "
                        "from Etesiai Echo." % title
                    ),
                },
                "status": {"privacyStatus": "public"},
            },
            timeout=60,
        )
        return body["id"]

    def add_to_playlist(self, playlist_id, video_id):
        body = self._pl_call(
            "POST", PLAYLIST_ITEMS_URL,
            params={"part": "snippet"},
            json={"snippet": {
                "playlistId": playlist_id,
                "resourceId": {"kind": "youtube#video", "videoId": video_id},
            }},
            timeout=60,
        )
        return body["id"]

    # ----------------------------------------------------------- thumbnails

    def set_thumbnail(self, video_id, image_path):
        """Set a custom thumbnail. Same youtube.force-ssl scope as
        playlists. Best-effort; failures are logged by the caller."""
        from google.auth.exceptions import RefreshError

        size = os.path.getsize(image_path)
        if size > 2 * 1024 * 1024:
            raise YouTubeError(
                "thumbnail too large (%d bytes, max 2MB)" % size)
        if image_path.lower().endswith(".png"):
            mime = "image/png"
        elif image_path.lower().endswith((".jpg", ".jpeg")):
            mime = "image/jpeg"
        else:
            raise YouTubeError("thumbnail must be PNG or JPG: %s" % image_path)
        with open(image_path, "rb") as f:
            data = f.read()
        try:
            r = self._pl_session().post(
                THUMBNAILS_URL,
                params={"videoId": video_id},
                headers={"Content-Type": mime},
                data=data,
                timeout=120,
            )
        except RefreshError as exc:
            raise PlaylistScopeMissing(
                "the YouTube refresh token must be re-consented with "
                "the youtube.force-ssl scope (%s)" % exc
            )
        if r.status_code in (200, 201):
            return True
        reason = ""
        try:
            reason = r.json()["error"]["errors"][0]["reason"]
        except Exception:
            pass
        if r.status_code in (400, 401, 403) and reason in (
            "insufficientPermissions", "insufficientAccess",
            "unauthorized",
        ):
            raise PlaylistScopeMissing(
                "thumbnail call failed (%s %s): the YouTube refresh "
                "token must be re-consented with the "
                "youtube.force-ssl scope" % (r.status_code, reason)
            )
        raise YouTubeError(
            "thumbnail call failed: %s %s" % (r.status_code, r.text[:400])
        )


def _error_reason(body):
    try:
        return body["error"]["errors"][0]["reason"]
    except Exception:
        return ""


def describe_error(exc) -> str:
    if isinstance(exc, QuotaExceeded):
        return "quota_exceeded"
    return "error: %s" % exc


def describe_playlist_error(exc) -> str:
    if isinstance(exc, PlaylistScopeMissing):
        return "playlist scope missing: %s" % exc
    return "error: %s" % exc


def describe_thumbnail_error(exc) -> str:
    if isinstance(exc, PlaylistScopeMissing):
        return "thumbnail scope missing: %s" % exc
    return "error: %s" % exc

