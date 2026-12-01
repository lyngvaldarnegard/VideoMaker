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


def normalize_clip(src, dest, max_seconds=MAX_CLIP_SECONDS):
    """Re-encode a clip to 1280x720@24fps, capped, faded, no audio."""
    from worker.rendering.video import probe_duration_seconds

    duration = probe_duration_seconds(src)
    use = min(duration, max_seconds)
    fade_out_start = max(0.0, use - FADE_SECONDS)
    vf = (
        "scale=%d:%d:force_original_aspect_ratio=increase,"
        "crop=%d:%d,setsar=1,"
        "fade=t=in:st=0:d=%.2f,fade=t=out:st=%.2f:d=%.2f"
        % (WIDTH, HEIGHT, WIDTH, HEIGHT, FADE_SECONDS, fade_out_start, FADE_SECONDS)
    )
    _run([
        "ffmpeg", "-y",
        "-t", "%.3f" % use,
        "-i", src,
        "-vf", vf,
        "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        dest,
    ])
    return dest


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
                         audio_bitrate="160k", test_seconds=None):
    """Loop the reel over the full audio, encode the final MP4."""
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
    _run(cmd)
    os.remove(list_path)
    return out_path


def collect_clips(pexels, queries, workdir, target_seconds):
    """Search Pexels and download clips until target_seconds is reached.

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
            dest = os.path.join(workdir, "raw_%03d.mp4" % (len(clips) + 1))
            try:
                pexels.download(v["url"], dest)
            except Exception:
                continue
            clips.append({
                "path": dest,
                "id": v["id"],
                "duration": v["duration"],
                "user": v["user"],
            })
            total += v["duration"]
    if total < MIN_REEL_SECONDS:
        raise RuntimeError(
            "insufficient footage found (%.0fs of %.0fs target)"
            % (total, target_seconds)
        )
    return clips
