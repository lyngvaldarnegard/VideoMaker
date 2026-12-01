# AI Music Video pipeline (Essays Europa Music)

Managed Mistral Workflow that turns finished AI-music albums in Google Drive
into full-length YouTube videos, server-side, with ffmpeg. No Kapwing, no
export caps, no watermark.

## What it does

For every album folder under the shared Drive root that contains a
`RENDER.json` marker but no video yet:

1. Downloads the WAV masters from Drive (service account, full size).
2. Builds chapter timestamps from the actual WAV durations.
3. Renders one MP4: cover image (from the folder, or a procedural
   gradient), H.264 `-tune stillimage` at 2 fps, AAC 160k, `+faststart`.
4. Uploads the MP4 back to the album folder in Drive — the
   quota-independent archive deliverable.
5. Writes `AI_VIDEO_RENDER.json` (chapters, metadata, state) to the folder.
6. Best-effort uploads to YouTube (OAuth refresh token). On quota
   failure the render still succeeds; `scan` retries the upload on a
   later run.

`RENDER.json` (written by the music routine when an album is complete):

```json
{
  "album": "Library Hours",
  "theme": "lofi",
  "status": "ready",
  "tracks": ["Dusty Window Seat", "Coffee-Stained Notes"],
  "youtube": {"title": "optional override", "tags": ["..."]}
}
```

`tracks` (optional, ordered) overrides the default created-time order.
`youtube` overrides title/description/tags.

## Workflow input

```json
{"mode": "scan", "root_folder_id": "<AI Music folder id>", "max_albums": 1}
```

- `scan` — render marked albums, retry pending YouTube uploads.
- `render_album` — force one `album_folder_id` (marker optional).
- `selftest` — ffmpeg/cover/chapters test, no Drive/YouTube needed.
- `test_seconds > 0` — truncate the render and skip all uploads.

## Secrets (one-time setup, workspace Secrets Manager)

| Secret (lowercase)  | Env var              | Content                                    |
|--------------------|----------------------|--------------------------------------------|
| `gdrive_sa_json`    | `GDRIVE_SA_JSON`     | Google service-account JSON, Drive scope. Share the album folder tree with the SA email. |
| `youtube_refresh_token` | `YOUTUBE_REFRESH_TOKEN` | OAuth refresh token of the channel owner (youtube.upload scope). |
| `youtube_client_id` | `YOUTUBE_CLIENT_ID`  | OAuth client ID.                           |
| `youtube_client_secret` | `YOUTUBE_CLIENT_SECRET` | OAuth client secret.                |

Without these, `selftest` works; `scan`/`render_album` fail fast with a
clear error.

## Layout

```
Dockerfile            python:3.12-slim + ffmpeg, CMD runs the worker
requirements.txt      mistralai-workflows, pydantic, google-auth, requests
worker/entrypoints/   worker entrypoint (SDK reads the injected SA token)
worker/workflows/     render_album_video workflow + activities
worker/integrations/  Drive + YouTube clients (resumable uploads)
worker/rendering/     ffmpeg render, chapters, procedural cover
```
