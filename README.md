# AI Music Video pipeline (Essays Europa Music)

Managed Mistral Workflow that turns finished AI-music albums and
national anthems into full YouTube videos, server-side, with ffmpeg.
No Kapwing, no export caps, no watermark.

## What it does

Two video types, one upload per day:

1. **Album videos** — for every album folder under the shared Drive
   root that contains a `RENDER.json` marker but no video yet:
   - Downloads the WAV masters from Drive (service account, full size).
   - Builds chapter timestamps from the actual WAV durations.
   - Fetches themed stock footage clips (Pexels, or Pixabay as
     fallback), normalizes them to 1280x720@24fps and builds a reel
     of up to 15 minutes.
   - Renders one MP4: the footage reel loops over the full album
     audio, H.264/AAC 160k, `+faststart`.
   - Uploads the MP4 back to the album folder in Drive — the
     quota-independent archive deliverable.
   - Writes `AI_VIDEO_RENDER.json` (chapters, metadata, clip credits,
     state) to the folder.
   - Best-effort uploads to YouTube (OAuth refresh token). On quota
     failure the render still succeeds; `scan` retries the upload on
     a later run.

2. **Anthem + famous-song videos** — when a scan produces no new album
   video, the workflow renders the next item in the daily queue:
   - Anthems: sovereign states with anthem audio, via one Wikidata
     SPARQL query (country → anthem → audio file), cached in Drive
     for 7 days.
   - Famous patriotic/folk songs, interleaved one per three anthems:
     Battle Hymn of the Republic, Rule Britannia!, Waltzing Matilda,
     Auld Lang Syne, Amazing Grace, Danny Boy, Greensleeves, Kalinka
     (public-domain / CC recordings from Wikimedia Commons, verified).
   - Audio: the freely licensed recording from Wikimedia Commons
     (license and artist go into the video description).
   - Footage: Pexels/Pixabay clips matching the country (landscape,
     nature, aerial, city).
   - Queue: `Anthems/ANTHEM_QUEUE.json` in Drive; countries in GDP
     order, largest economy first (World Bank nominal;
     `worker/integrations/gdp_order.py`), famous songs interleaved one
     per three anthems, historic/no-data states alphabetical at the
     tail. Max one video per day (Oslo date).
   - Playlist: every anthem/song video is added to a per-country
     YouTube playlist (find-or-create, public). Best effort: if the
     YouTube token lacks the `youtube.force-https` scope, the video
     still uploads and the log records `youtube_playlist_error`.
   - Same deliverable order: MP4 to Drive `Anthems/` first, then
     YouTube best-effort, then `ANTHEM_RENDER - <Title>.json` log.

**Custom thumbnails** (Sigurd, 01.12.2026: images as thumbnails): after
a successful YouTube upload the workflow sets a 1280x720 custom
thumbnail via `thumbnails.set` — album videos use the album folder's own
cover image (any image file named like cover/artwork/front), else the
procedural theme gradient PNG; anthem/song videos use a deterministic
per-country gradient; retried uploads get the same treatment. Needs the
`youtube.force-https` scope (same re-consent as playlists) and a channel
allowed custom thumbnails. Best effort: failures are logged as
`youtube_thumbnail_error` and never block the upload.

**Binding rule:** every video is real moving footage. If footage is
unavailable (no API key, no search results), the render is SKIPPED
with a reason — never rendered as a still image or slideshow.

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
`youtube` overrides title/description/tags. `theme` picks the footage
query set (lofi, ambient, piano, neoclassical, synthwave, jazz,
baroque, chiptune).

## Workflow input

```json
{"mode": "scan", "root_folder_id": "<AI Music folder id>", "max_albums": 1}
```

- `scan` — render marked albums, retry pending YouTube uploads; if
  nothing was published this run, render the day's anthem/song.
- `render_album` — force one `album_folder_id` (marker optional).
- `anthem` — render one `country` (or the next one in the queue).
- `selftest` — ffmpeg/footage/chapters test, no Drive/YouTube/Pexels
  needed (synthetic lavfi clips).
- `test_seconds > 0` — truncate the render and skip all uploads.

## Secrets (one-time setup, workspace Secrets Manager)

| Secret (lowercase)  | Env var              | Content                                    |
|--------------------|----------------------|--------------------------------------------|
| `gdrive_sa_json`    | `GDRIVE_SA_JSON`     | Google service-account JSON, Drive scope. Share the album folder tree with the SA email. Reads only. |
| `drive_refresh_token` | `DRIVE_REFRESH_TOKEN` | OAuth refresh token as the human user, drive scope. ALL writes go through this (Google blocks SA-owned files). |
| `youtube_refresh_token` | `YOUTUBE_REFRESH_TOKEN` | OAuth refresh token of the channel owner (youtube.upload scope). For per-country playlists and custom thumbnails, re-consent with youtube.upload + youtube.force-https and update this secret. |
| `youtube_client_id` | `YOUTUBE_CLIENT_ID`  | OAuth client ID.                           |
| `youtube_client_secret` | `YOUTUBE_CLIENT_SECRET` | OAuth client secret.                |
| `pexels_api_key`    | `PEXELS_API_KEY`     | Free Pexels API key (pexels.com/api). Optional: Pexels has paused new key issuance; used only if you already hold a key. |
| `pixabay_api_key`   | `PIXABAY_API_KEY`    | Free Pixabay API key (pixabay.com/api/docs). Fallback footage provider, used when no Pexels key is bound. |

One footage key is required for ALL video rendering: `pexels_api_key`
if you hold one, otherwise `pixabay_api_key`. Without a footage key
and `drive_refresh_token`, `selftest` works and `scan` reports skips
with a clear reason; no video is rendered.

## Layout

```
Dockerfile            python:3.12-slim + ffmpeg, CMD runs the worker
requirements.txt      mistralai-workflows, pydantic, google-auth, requests
worker/entrypoints/   worker entrypoint (SDK reads the injected SA token)
worker/workflows/     render_album_video workflow + activities
worker/integrations/  Drive, YouTube, Pexels, Pixabay, Wikidata, Commons clients, GDP order
worker/rendering/     footage pipeline, ffmpeg render, chapters, cover
```
