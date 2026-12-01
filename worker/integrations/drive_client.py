"""Google Drive client for the worker container.

Service-account JSON arrives via the GDRIVE_SA_JSON secret. The album
folder tree must be shared with the service-account email (one-time,
by the owner). Full drive scope: list, download, upload, update.
"""
import json
import os

import requests
from google.oauth2 import service_account
from google.auth.transport.requests import AuthorizedSession

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
CHUNK = 32 * 1024 * 1024

RENDER_MARKER = "RENDER.json"          # written by the music routine when the album is ready
RENDER_LOG = "AI_VIDEO_RENDER.json"    # written by this workflow when a video exists


class DriveError(RuntimeError):
    pass


def sa_credentials():
    raw = os.environ.get("GDRIVE_SA_JSON", "").strip()
    if not raw:
        raise DriveError(
            "GDRIVE_SA_JSON is not set: create the service-account secret "
            "and bind it to the deployment."
        )
    info = json.loads(raw)
    return service_account.Credentials.from_service_account_info(
        info, scopes=[DRIVE_SCOPE]
    )


class DriveClient:
    def __init__(self, creds=None):
        self.session = AuthorizedSession(creds or sa_credentials())

    # ------------------------------------------------------------ listing
    def list_children(self, folder_id):
        out = []
        page_token = None
        while True:
            params = {
                "q": "'%s' in parents and trashed = false" % folder_id,
                "fields": "nextPageToken, files(id,name,mimeType,size,createdTime)",
                "pageSize": 200,
                "orderBy": "folder,createdTime",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            r = self.session.get(API + "/files", params=params, timeout=60)
            r.raise_for_status()
            data = r.json()
            out.extend(data.get("files", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                return out

    # ------------------------------------------------------------ folders
    def create_folder(self, parent_id, name):
        metadata = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        }
        r = self.session.post(
            API + "/files",
            params={"fields": "id,name", "supportsAllDrives": "true"},
            json=metadata,
            timeout=60,
        )
        if r.status_code not in (200, 201):
            raise DriveError(
                "folder create failed: %s %s" % (r.status_code, r.text[:500])
            )
        return r.json()

    # ---------------------------------------------------------- download
    def download_file(self, file_id, dest_path, size_hint=None):
        url = "%s/files/%s" % (API, file_id)
        with self.session.get(
            url, params={"alt": "media", "supportsAllDrives": "true"},
            stream=True, timeout=300,
        ) as r:
            r.raise_for_status()
            done = 0
            with open(dest_path, "wb") as f:
                for chunk in r.iter_content(1024 * 1024):
                    f.write(chunk)
                    done += len(chunk)
        if size_hint is not None and done != int(size_hint):
            raise DriveError(
                "download size mismatch for %s: %d != %d"
                % (file_id, done, int(size_hint))
            )
        return dest_path

    # ------------------------------------------------------------ upload
    def _resumable_session(self, url, metadata, content_type, total):
        r = self.session.post(
            url,
            params={"uploadType": "resumable", "supportsAllDrives": "true",
                    "fields": "id,name,size"},
            headers={
                "X-Upload-Content-Type": content_type,
                "X-Upload-Content-Length": str(total),
            },
            json=metadata,
            timeout=120,
        )
        if r.status_code not in (200, 201):
            raise DriveError("resumable init failed: %s %s" % (r.status_code, r.text[:500]))
        return r.headers["Location"]

    def _put_chunks(self, session_uri, src_path, content_type, total):
        with open(src_path, "rb") as f:
            start = 0
            while True:
                chunk = f.read(CHUNK)
                if not chunk and start > 0:
                    break
                end = start + len(chunk) - 1
                headers = {"Content-Range": "bytes %d-%d/%d" % (start, end, total)}
                if chunk:
                    headers["Content-Type"] = content_type
                r = self.session.put(session_uri, data=chunk, headers=headers, timeout=600)
                if r.status_code in (200, 201):
                    return r.json()
                if r.status_code != 308:
                    raise DriveError(
                        "chunk upload failed: %s %s" % (r.status_code, r.text[:500])
                    )
                if chunk:
                    start = end + 1
                else:
                    break
        raise DriveError("resumable upload ended without a final response")

    def upload_resumable(self, folder_id, name, path, mime):
        total = os.path.getsize(path)
        metadata = {"name": name, "parents": [folder_id]}
        uri = self._resumable_session(
            UPLOAD_API + "/files", metadata, mime, total
        )
        info = self._put_chunks(uri, path, mime, total)
        return info

    def upload_json(self, folder_id, name, obj):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        metadata = {
            "name": name,
            "parents": [folder_id],
            "mimeType": "application/json",
        }
        files = {
            "metadata": (None, json.dumps(metadata), "application/json"),
            "file": (name, body, "application/json"),
        }
        r = self.session.post(
            UPLOAD_API + "/files",
            params={"uploadType": "multipart", "fields": "id", "supportsAllDrives": "true"},
            files=files,
            timeout=120,
        )
        if r.status_code not in (200, 201):
            raise DriveError("json upload failed: %s %s" % (r.status_code, r.text[:500]))
        return r.json()

    def update_json(self, file_id, obj):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        r = self.session.patch(
            "%s/upload/files/%s" % (UPLOAD_API, file_id),
            params={"uploadType": "media", "fields": "id", "supportsAllDrives": "true"},
            data=body,
            headers={"Content-Type": "application/json"},
            timeout=120,
        )
        if r.status_code not in (200, 201):
            raise DriveError("json update failed: %s %s" % (r.status_code, r.text[:500]))
        return r.json()

    def read_json(self, file_id):
        r = self.session.get(
            "%s/files/%s" % (API, file_id),
            params={"alt": "media", "supportsAllDrives": "true"},
            timeout=60,
        )
        r.raise_for_status()
        return r.json()


def write_credentials_available():
    """OAuth writer (the human account) availability.

    Since late 2025 Google blocks service accounts from owning files
    ("Service Accounts do not have storage quota"), so every WRITE
    (upload/update) must go through OAuth as the human user. Reads
    stay on the service account.
    """
    return all(
        os.environ.get(k, "").strip()
        for k in (
            "DRIVE_REFRESH_TOKEN",
            "YOUTUBE_CLIENT_ID",
            "YOUTUBE_CLIENT_SECRET",
        )
    )


class DriveWriter(DriveClient):
    """Drive client authenticated as the human user (OAuth refresh token).

    Shares all methods with DriveClient; only the credential source
    differs. Env vars: DRIVE_REFRESH_TOKEN + YOUTUBE_CLIENT_ID +
    YOUTUBE_CLIENT_SECRET (the same OAuth client as YouTube, with
    the drive scope consented).
    """

    def __init__(self):
        from google.oauth2.credentials import Credentials

        creds = Credentials(
            token=None,
            refresh_token=os.environ["DRIVE_REFRESH_TOKEN"].strip(),
            client_id=os.environ["YOUTUBE_CLIENT_ID"].strip(),
            client_secret=os.environ["YOUTUBE_CLIENT_SECRET"].strip(),
            token_uri="https://oauth2.googleapis.com/token",
            scopes=[DRIVE_SCOPE],
        )
        super().__init__(creds)
