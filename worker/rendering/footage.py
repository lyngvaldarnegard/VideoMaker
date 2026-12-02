"""Footage pipeline: Pexels clips -> normalized reel -> MP4 with audio.

Binding requirement: videos are real moving footage, never still
images or photo slideshows.
"""
import os
import subprocess

FPS = 24
WIDTH = 1280
HEIGHT = 720
MAX_CLIP_SECONDS = 45.0
FADE_SECONDS = 0.5
MIN_REEL_SECONDS = 60.0


def _run(cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            "ffmpeg failed (rc=%d): %s" % (proc.returncode, (proc.stderr or "")[-2000:])
        )


def _run_with_progress(cmd, total_seconds, progress, min_interval=15.0):
    """Run ffmpeg with -progress pipe:1 and report encode progress.

    `cmd` ends with the output path; -progress/-nostats are inserted
    before it. Calls progress({"seconds_done", "total_seconds",
    "percent"}) at most once per min_interval. Errors inside progress
    never abort the encode.
    """
    import time as _time

    full = list(cmd)
    out = full.pop()
    full += ["-progress", "pipe:1", "-nostats", out]
    proc = subprocess.Popen(
        full, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    last = 0.0
    seconds_done = 0.0
    try:
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                # out_time_ms is microseconds too in several ffmpeg versions
                try:
                    seconds_done = int(line.split("=", 1)[1]) / 1_000_000.0
                except ValueError:
                    continue
            elif line.startswith("out_time="):
                parts = line.split("=", 1)[1].split(":")
                try:
                    seconds_done = (
                        int(parts[0]) * 3600 + int(parts[1]) * 60
                        + float(parts[2])
                    )
                except (ValueError, IndexError):
                    continue
            else:
                continue
            now = _time.monotonic()
            if progress and now - last >= min_interval:
                last = now
                try:
                    progress({
                        "seconds_done": round(seconds_done, 1),
                        "total_seconds": round(float(total_seconds), 1),
                        "percent": round(
                            100.0 * seconds_done / float(total_seconds), 1
                        ) if total_seconds else None,
                    })
                except Exception:
                    pass
        _, err = proc.communicate()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(
            "ffmpeg failed (rc=%d): %s" % (proc.returncode, (err or "")[-2000:])
        )


def normalize_clip(src, dest, max_seconds=MAX_CLIP_SECONDS, start=0.0):
    """Re-encode a clip to 1280x720@24fps, capped, faded, no audio.

    start > 0 seeks into the source first (input seek, fast).
    """
    from worker.rendering.video import probe_duration_seconds

    duration = probe_duration_seconds(src)
    use = min(duration - start, max_seconds)
    if use <= 0:
        raise ValueError("normalize_clip: empty range (start=%s, dur=%s)"
                         % (start, duration))
    fade_out_start = max(0.0, use - FADE_SECONDS)
    vf = (
        "scale=%d:%d:force_original_aspect_ratio=increase,"
        "crop=%d:%d,setsar=1,"
        "fade=t=in:st=0:d=%.2f,fade=t=out:st=%.2f:d=%.2f"
        % (WIDTH, HEIGHT, WIDTH, HEIGHT, FADE_SECONDS, fade_out_start, FADE_SECONDS)
    )
    cmd = ["ffmpeg", "-y"]
    if start > 0:
        cmd += ["-ss", "%.3f" % start]
    cmd += [
        "-t", "%.3f" % use,
        "-i", src,
        "-vf", vf,
        "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        dest,
    ]
    _run(cmd)
    return dest


def split_clip(src, workdir, max_seconds=MAX_CLIP_SECONDS, max_chunks=24):
    """Split a long clip into consecutive normalized chunks.

    Used for per-country custom footage (e.g. a full historical film
    longer than MAX_CLIP_SECONDS): every chunk is normalized like a
    stock clip, then concatenated by build_reel.
    """
    from worker.rendering.video import probe_duration_seconds

    os.makedirs(workdir, exist_ok=True)
    total = probe_duration_seconds(src)
    chunks = []
    start = 0.0
    i = 1
    while start < total - 0.5 and len(chunks) < max_chunks:
        dest = os.path.join(workdir, "clip_%03d.mp4" % i)
        normalize_clip(src, dest, max_seconds=max_seconds, start=start)
        chunks.append(dest)
        start += max_seconds
        i += 1
    if not chunks:
        raise ValueError("split_clip: source too short (%.1fs)" % total)
    return chunks


def build_reel(clip_paths, reel_path):
    """Normalize clips and concatenate them (safe: identical codecs)."""
    from worker.rendering.video import _concat_list

    workdir = os.path.dirname(reel_path) or "."
    norm_paths = []
    for i, src in enumerate(clip_paths, 1):
        dest = os.path.join(workdir, "clip_%03d.mp4" % i)
        normalize_clip(src, dest)
        norm_paths.append(dest)
    list_path = reel_path + ".concat.txt"
    _concat_list(norm_paths, list_path)
    _run([
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", list_path,
        "-c", "copy",
        reel_path,
    ])
    os.remove(list_path)
    return reel_path


def render_footage_video(reel_path, audio_paths, out_path, duration,
                         audio_bitrate="160k", test_seconds=None,
                         progress=None):
    """Loop the reel over the full audio, encode the final MP4.

    progress (optional callable) receives encode progress dicts while
    ffmpeg runs; see _run_with_progress.
    """
    from worker.rendering.video import _concat_list

    if test_seconds:
        duration = float(test_seconds)
    list_path = out_path + ".audio.txt"
    _concat_list(audio_paths, list_path)
    cmd = [
        "ffmpeg", "-y",
        "-stream_loop", "-1", "-i", reel_path,
        "-f", "concat", "-safe", "0",
        "-i", list_path,
        "-map", "1:a", "-map", "0:v",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-c:a", "aac", "-b:a", audio_bitrate, "-ar", "44100",
        "-t", "%.3f" % float(duration),
        "-movflags", "+faststart",
        out_path,
    ]
    if progress:
        _run_with_progress(cmd, float(duration), progress)
    else:
        _run(cmd)
    os.remove(list_path)
    return out_path


def qc_clip(path, min_seconds=2.0, min_width=960, max_black_fraction=0.6):
    """Lightweight footage check (Sigurd, 02.12.2026): probe resolution
    and duration, and sample 10 s in the middle of the clip for
    black/broken frames. Returns
    {ok, reason, width, height, duration, black_fraction}.
    """
    import json
    import re
    import subprocess as sp

    proc = sp.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height:format=duration",
         "-of", "json", path],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return {"ok": False,
                "reason": "ffprobe failed: %s" % (proc.stderr or "")[-200:]}
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return {"ok": False, "reason": "ffprobe: unparsable output"}
    stream = (data.get("streams") or [{}])[0]
    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    duration = float((data.get("format") or {}).get("duration") or 0.0)

    reasons = []
    if duration < min_seconds:
        reasons.append("clip too short (%.1fs)" % duration)
    if width < min_width:
        reasons.append("resolution too low (%dx%d)" % (width, height))

    black_fraction = 0.0
    if duration > 0:
        mid = max(0.0, duration / 2.0 - 5.0)
        proc2 = sp.run(
            ["ffmpeg", "-hide_banner", "-ss", "%.2f" % mid, "-t", "10",
             "-i", path, "-vf", "blackdetect=d=0.05:pix_th=0.05",
             "-an", "-f", "null", "-"],
            capture_output=True, text=True,
        )
        black = 0.0
        bstart = None
        for m in re.finditer(r"black_(start|end):\s*([\d.]+)",
                             proc2.stderr or ""):
            if m.group(1) == "start":
                bstart = float(m.group(2))
            elif bstart is not None:
                black += max(0.0, float(m.group(2)) - bstart)
                bstart = None
        if bstart is not None:
            black += 10.0
        black_fraction = min(1.0, black / 10.0)
        if black_fraction > max_black_fraction:
            reasons.append("middle sample %.0f%% black"
                           % (100.0 * black_fraction))

    return {
        "ok": not reasons,
        "reason": "; ".join(reasons),
        "width": width,
        "height": height,
        "duration": duration,
        "black_fraction": round(black_fraction, 3),
    }


def _tags_match(tags, tokens):
    """True if any token appears in the clip tags as a whole word.

    Pixabay's fuzzy search returns clips from other countries ("united
    states landscape" returned Ukrainian flag and UK beach clips), so
    anthem footage must be verified against the target country before
    download. Word matching avoids "uk" matching inside "ukraine".
    """
    import re

    if not tags or not tokens:
        return False
    hay = " " + re.sub(r"[^a-z0-9]+", " ", (tags or "").lower()) + " "
    for token in tokens:
        tok = re.sub(r"[^a-z0-9]+", " ", token.lower()).strip()
        if tok and " " + tok + " " in hay:
            return True
    return False


def collect_clips(pexels, queries, workdir, target_seconds, require_tags=None):
    """Search Pexels and download clips until target_seconds is reached.

    require_tags: when set (list of tokens), a clip is downloaded only
    if its tags match one of the tokens (word match, case-insensitive).
    Results without tags are skipped — wrong-country footage must never
    be published, so an unverifiable clip is treated as a non-match.

    Returns [{path, id, duration, user}, ...]. Raises if under
    MIN_REEL_SECONDS of footage could be collected.
    """
    os.makedirs(workdir, exist_ok=True)
    seen = set()
    clips = []
    total = 0.0
    for query in queries:
        if total >= target_seconds:
            break
        try:
            results = pexels.search_videos(query)
        except Exception:
            continue
        for v in results:
            if v["id"] in seen or total >= target_seconds:
                continue
            seen.add(v["id"])
            if require_tags and not _tags_match(v.get("tags"), require_tags):
                continue
            dest = os.path.join(workdir, "raw_%03d.mp4" % (len(clips) + 1))
            try:
                pexels.download(v["url"], dest)
            except Exception:
                continue
            # Sigurd, 02.12 QC: check the footage a little — resolution,
            # length and a mid-clip black-frame sample. A clip that
            # fails QC is dropped, never published.
            qc = qc_clip(dest)
            if not qc["ok"]:
                try:
                    os.remove(dest)
                except OSError:
                    pass
                continue
            clips.append({
                "path": dest,
                "id": v["id"],
                "duration": v["duration"],
                "user": v["user"],
                "tags": v.get("tags") or "",
                "qc": qc,
            })
            total += v["duration"]
    if total < MIN_REEL_SECONDS:
        raise RuntimeError(
            "insufficient footage found (%.0fs of %.0fs target)"
            % (total, target_seconds)
        )
    return clips
