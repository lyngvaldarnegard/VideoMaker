"""Footage pipeline: Pexels clips -> normalized reel -> MP4 with audio.

Binding requirement: videos are real moving footage, never still
images or photo slideshows.
"""
import os
import subprocess

FPS = 24
WIDTH = 1920
HEIGHT = 1080
# Sigurd, 02.12.2026 (chat): NO FADE STAGE AT ALL - the old zero
# fade constant is removed; no fade filter is ever applied, not even
# a zero-length one. Clips are cut and concatenated raw; the only
# motion between clips is the hard cut itself.
MAX_CLIP_SECONDS = 45.0
MIN_REEL_SECONDS = 60.0

# Sigurd, 02.12.2026: clips should change about every 10 s, preferably
# snapped to musical beats (onsets) so cuts land on the music.
CUT_TARGET_SECONDS = 5.0  # Sigurd 05.12 (BINDING): clips ~5 s
CUT_MIN_SECONDS = 5.0  # Sigurd 05.12 (BINDING): never less than 5 s
CUT_MAX_SECONDS = 10.0  # Sigurd 05.12 (BINDING): never more than 10 s
CUT_SNAP_SECONDS = 3.0
MAX_TIMED_SEGMENTS = 200  # 05.12: ~5 s cuts need up to total/5 segments
SCENIC_END_SECONDS = 15.0  # Sigurd 05.12: a longer scenic cut plays at the VERY END
SCENIC_END_MAX_SECONDS = 20.0


def _run(cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            "ffmpeg failed (rc=%d): %s" % (proc.returncode, (proc.stderr or "")[-2000:])
        )


def black_runs(path, min_run=0.05, pix_th=0.05):
    """Full-clip blackdetect scan (Sigurd, 02.12.2026 chat order).

    Source clips can carry black heads/tails that a mid-clip sample
    misses; those dark frames then land on the hard cuts in the reel
    ("a full second of dark"). Returns ([(start, end), ...], duration).
    """
    import re
    from worker.rendering.video import probe_duration_seconds
    duration = probe_duration_seconds(path)
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", path,
         "-vf", "blackdetect=d=%.2f:pix_th=%.2f" % (min_run, pix_th),
         "-an", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    runs = []
    start = None
    for m in re.finditer(r"black_(start|end):\s*([\d.]+)", proc.stderr or ""):
        if m.group(1) == "start":
            start = float(m.group(2))
        elif start is not None:
            runs.append((start, float(m.group(2))))
            start = None
    if start is not None:
        runs.append((start, duration))
    return runs, duration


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
    """Re-encode a clip to 1920x1080@24fps, capped, hard cut (no fade), no audio.

    start > 0 seeks into the source first (input seek, fast).
    """
    from worker.rendering.video import probe_duration_seconds

    duration = probe_duration_seconds(src)
    # Sigurd, 02.12.2026: trim black head/tail of the SOURCE so no dark
    # frames from the stock clip ever reach the reel. The requested
    # start offset applies first, then black runs covering the range
    # edges push the cut window inward.
    try:
        runs, _ = black_runs(src)
    except Exception:
        runs = []
    head_black = 0.0
    tail_black = 0.0
    for bs, be in runs:
        if bs <= start + 0.01:
            head_black = max(head_black, be - start)
        if be >= duration - 0.01:
            tail_black = max(tail_black, duration - bs)
    eff_start = start + head_black
    eff_end = duration - tail_black
    use = min(eff_end - eff_start, max_seconds)
    if use <= 0.5:
        raise ValueError("normalize_clip: empty/black range "
                         "(start=%s, head_black=%.2f, tail_black=%.2f, dur=%s)"
                         % (start, head_black, tail_black, duration))
    start = eff_start
    vf = (
        "scale=%d:%d:force_original_aspect_ratio=increase,"
        "crop=%d:%d,setsar=1"
        % (WIDTH, HEIGHT, WIDTH, HEIGHT)
    )
    cmd = ["ffmpeg", "-y"]
    if start > 0:
        cmd += ["-ss", "%.3f" % start]
    cmd += [
        "-t", "%.3f" % use,
        "-i", src,
        "-vf", vf,
        "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "17",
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


def _audio_onsets(audio_path, sr=8000, hop=0.02):
    """Decode audio to mono PCM and return onset times (seconds).

    An onset is a frame whose mean-square energy rises well above the
    recent local average (a percussive start / musical beat). Pure
    stdlib; ~8 kHz keeps the Python loop fast even for long audio.
    """
    import array
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", audio_path,
         "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
        capture_output=True,
    )
    data = proc.stdout
    if not data:
        return []
    samples = array.array("h")
    samples.frombytes(data[: (len(data) // 2) * 2])
    frame = max(1, int(sr * hop))
    energies = []
    for i in range(0, len(samples) - frame, frame):
        acc = 0
        for x in samples[i:i + frame]:
            acc += x * x
        energies.append(acc / frame)
    onsets = []
    window = 25  # ~0.5 s of history
    for i in range(1, len(energies)):
        start = max(0, i - window)
        local = sum(energies[start:i]) / max(1, i - start)
        if local > 0 and energies[i] > 1.5 * local \
                and energies[i] > 1.2 * energies[i - 1]:
            onsets.append(i * hop)
    return onsets


def beat_segments(audio_path, target=CUT_TARGET_SECONDS, total=None):
    """Segment durations (~`target` s each) snapped to musical onsets.

    Lays a grid of n segments over `total` seconds, snaps every interior
    boundary to the nearest onset within +/- CUT_SNAP_SECONDS, clamps
    each segment to [CUT_MIN_SECONDS, CUT_MAX_SECONDS] (= [5, 10] s,
    Sigurd 05.12 BINDING) with NO rescale afterwards, and lays at least
    10 segments. Falls back to a fixed grid when onset detection yields
    nothing. Returns (segments, beat_snapped).
    """
    from worker.rendering.video import probe_duration_seconds
    if total is None:
        total = probe_duration_seconds(audio_path)
    total = float(total)
    if total <= 0:
        return [CUT_TARGET_SECONDS], False
    # Sigurd 05.12 (BINDING): a video must have at least 10 clips
    n = max(10, min(MAX_TIMED_SEGMENTS, int(round(total / float(target)))))
    try:
        onsets = _audio_onsets(audio_path)
    except Exception:
        onsets = []
    boundaries = [0.0]
    snapped_any = False
    for i in range(1, n):
        b = total * i / float(n)
        if onsets:
            best = None
            for o in onsets:
                if abs(o - b) <= CUT_SNAP_SECONDS and (
                        best is None or abs(o - b) < abs(best - b)):
                    best = o
            if best is not None:
                b = best
                snapped_any = True
        boundaries.append(b)
    boundaries.append(total)
    segments = []
    for i in range(len(boundaries) - 1):
        seg = boundaries[i + 1] - boundaries[i]
        segments.append(min(CUT_MAX_SECONDS,
                            max(CUT_MIN_SECONDS, seg)))
    # Sigurd 05.12 (BINDING): each cut stays within [5, 10] s — NO rescale
    # afterwards (render_footage_video loops the reel over the full audio,
    # so the segments need not sum to `total`). EXCEPTION: the LAST cut is
    # a longer scenic one (15 s, max 20 s) — Sigurd 05.12.
    if segments:
        segments[-1] = min(SCENIC_END_MAX_SECONDS,
                           max(CUT_MIN_SECONDS, SCENIC_END_SECONDS))
    return segments, snapped_any


def build_reel_timed(clip_paths, reel_path, segments, seed=20261202):
    """Build a reel where the cut points follow `segments` (from
    beat_segments): one segment per cut, each taken at a random offset
    inside a (shuffled) source clip. Clips change ~every 10 s and the
    cuts land on beats when beat_segments snapped them. Since 05.12 the
    cuts are ~5 s (5-10 s), at least 10 per video (Sigurd, BINDING)."""
    import random
    from worker.rendering.video import _concat_list, probe_duration_seconds

    if not clip_paths:
        raise ValueError("build_reel_timed: no clips")
    rng = random.Random(seed)
    clips = list(clip_paths)
    rng.shuffle(clips)
    workdir = os.path.dirname(reel_path) or "."
    norm_paths = []
    for i, seg in enumerate(segments, 1):
        src = clips[(i - 1) % len(clips)]
        dur = probe_duration_seconds(src)
        start = rng.uniform(0.0, max(0.0, dur - seg)) if dur > seg else 0.0
        dest = os.path.join(workdir, "tcut_%03d.mp4" % i)
        normalize_clip(src, dest, max_seconds=seg, start=start)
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
                         audio_bitrate="256k", test_seconds=None,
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
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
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


def qc_clip(path, min_seconds=2.0, min_width=1280, max_black_fraction=0.05):
    """Lightweight footage check (Sigurd, 02.12.2026, tightened in
    chat same day): probe resolution and duration, and scan the WHOLE
    clip for black/broken frames (any single black run > 1 s or more
    than 5% total black rejects). Returns
    {ok, reason, width, height, duration, black_fraction, longest_black}.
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
    longest_black = 0.0
    if duration > 0:
        # Sigurd, 02.12.2026 (chat): scan the WHOLE clip for black
        # frames, not just a middle sample - dark heads/tails and
        # interior black runs all reject the clip.
        try:
            runs, _ = black_runs(path)
        except Exception:
            runs = []
        black = 0.0
        for bs, be in runs:
            black += max(0.0, be - bs)
            longest_black = max(longest_black, be - bs)
        black_fraction = min(1.0, black / duration)
        if black_fraction > max_black_fraction:
            reasons.append("clip %.0f%% black"
                           % (100.0 * black_fraction))
        if longest_black > 1.0:
            reasons.append("single black run %.1fs"
                           % longest_black)

    return {
        "ok": not reasons,
        "reason": "; ".join(reasons),
        "width": width,
        "height": height,
        "duration": duration,
        "black_fraction": round(black_fraction, 3),
        "longest_black": round(longest_black, 2),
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


def collect_clips(pexels, queries, workdir, target_seconds, require_tags=None,
                  min_clips=0, seed=None):
    """Search Pexels and download clips until target_seconds is reached.

    require_tags: when set (list of tokens), a clip is downloaded only
    if its tags match one of the tokens (word match, case-insensitive).
    Results without tags are skipped — wrong-country footage must never
    be published, so an unverifiable clip is treated as a non-match.

    min_clips: keep collecting until at least this many clips are in
    (Sigurd, 02.12: the reel changes clip ~every 10 s, so a 5-minute
    anthem needs ~30 clips, not 3 long ones).

    seed: when set, each query's results are shuffled with this seed so
    QC-retry attempts get a different clip mix.

    Returns [{path, id, duration, user}, ...]. Raises if under
    MIN_REEL_SECONDS of footage could be collected.
    """
    import random
    os.makedirs(workdir, exist_ok=True)
    rng = random.Random(seed) if seed is not None else None
    seen = set()
    clips = []
    total = 0.0

    def _done():
        return total >= target_seconds and len(clips) >= min_clips

    for query in queries:
        if _done():
            break
        try:
            results = pexels.search_videos(query)
        except Exception:
            continue
        if rng is not None:
            rng.shuffle(results)
        for v in results:
            if v["id"] in seen or _done():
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
    if total < MIN_REEL_SECONDS or len(clips) < min_clips:
        raise RuntimeError(
            "insufficient footage found (%.0fs of %.0fs target, "
            "%d clips of %d min)"
            % (total, target_seconds, len(clips), min_clips)
        )
    return clips
