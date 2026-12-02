"""ffmpeg rendering: WAV masters + one still cover -> MP4 (H.264/AAC).

No watermark by construction: only our own assets go in.
"""
import os
import subprocess


def _concat_list(wav_paths, list_path):
    with open(list_path, "w", encoding="utf-8") as f:
        for p in wav_paths:
            # concat demuxer quoting: escape single quotes
            f.write("file '" + p.replace("'", "'\\''") + "'\n")


def render_album_video(wav_paths, cover_png, out_path, test_seconds=None,
                       audio_bitrate="160k", fps=2, duration=None):
    """Concat the WAVs, loop the cover for the whole duration, encode MP4.

    `duration` (seconds) caps the output explicitly. -shortest alone
    overshoots with -loop 1 (trailing video-only segment), which would
    break chapter alignment, so an explicit -t is BINDING.
    test_seconds, when set, overrides duration.
    """
    list_path = out_path + ".concat.txt"
    _concat_list(wav_paths, list_path)

    if test_seconds:
        duration = float(test_seconds)

    cmd = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0", "-i", list_path,
        "-loop", "1", "-i", cover_png,
        "-map", "0:a", "-map", "1:v",
        "-c:v", "libx264", "-tune", "stillimage",
        "-pix_fmt", "yuv420p", "-r", str(fps),
        "-c:a", "aac", "-b:a", audio_bitrate, "-ar", "44100",
        "-shortest", "-movflags", "+faststart",
    ]
    if duration:
        cmd += ["-t", "%.3f" % float(duration)]
    cmd.append(out_path)

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            "ffmpeg failed (rc=%d): %s"
            % (proc.returncode, proc.stderr[-2000:])
        )
    os.remove(list_path)
    return out_path


def probe_duration_seconds(path) -> float:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1",
            path,
        ],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError("ffprobe failed: %s" % proc.stderr[-500:])
    return float(proc.stdout.strip())


def verify_render(mp4_path, expected_duration=None, max_black_fraction=0.005):
    """Post-render self-check (Sigurd, 02.12.2026): the run verifies its
    OWN output before it may be uploaded or marked done.

    Catches, deterministically and for free:
    - fade/transition-to-black at cuts: blackdetect over the WHOLE video
      (hard cuts have ~zero black frames; a 0.5 s fade per cut lights up)
    - silent / near-silent final audio: volumedetect on the rendered MP4
    - duration drift vs the source audio
    Returns {ok, reasons, duration, black_fraction, mean_volume_db,
    max_volume_db}."""
    import re
    dur = probe_duration_seconds(mp4_path)
    reasons = []
    if expected_duration:
        try:
            if abs(dur - float(expected_duration)) > 1.5:
                reasons.append("duration %.1fs != expected %.1fs"
                               % (dur, float(expected_duration)))
        except (TypeError, ValueError):
            pass
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", mp4_path,
         "-vf", "blackdetect=d=0.05:pix_th=0.10", "-an", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    black = 0.0
    bstart = None
    for m in re.finditer(r"black_(start|end):\s*([\d.]+)", proc.stderr or ""):
        if m.group(1) == "start":
            bstart = float(m.group(2))
        elif bstart is not None:
            black += max(0.0, float(m.group(2)) - bstart)
            bstart = None
    if bstart is not None:
        black += max(0.0, dur - bstart)
    frac = (black / dur) if dur > 0 else 1.0
    if frac > max_black_fraction:
        reasons.append("black/fade frames %.1f%% of video" % (100.0 * frac))
    proc2 = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", mp4_path,
         "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    err = proc2.stderr or ""
    mean_m = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", err)
    max_m = re.search(r"max_volume:\s*(-?[\d.]+)\s*dB", err)
    mean_db = float(mean_m.group(1)) if mean_m else -91.0
    max_db = float(max_m.group(1)) if max_m else -91.0
    if max_db <= -30.0 or mean_db <= -45.0:
        reasons.append("final audio near-silent (mean %.1f dB, max %.1f dB)"
                       % (mean_db, max_db))
    return {"ok": not reasons, "reasons": reasons, "duration": dur,
            "black_fraction": round(frac, 4),
            "mean_volume_db": mean_db, "max_volume_db": max_db}


def audio_qc(path, max_silent_fraction=0.5, min_mean_db=-45.0,
             min_max_db=-30.0) -> dict:
    """Lightweight "listen" check for a downloaded audio clip (Sigurd,
    02.12.2026): the file must actually contain audible music. Rejects
    silent / near-silent sources (bad or wrong tune files) before a
    render is spent on them.

    Returns {ok, reason, mean_volume_db, max_volume_db,
    silent_fraction, duration_seconds}. Never raises on ffmpeg output
    oddities — missing values are treated as silence (fail).
    """
    import re

    duration = probe_duration_seconds(path)
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", path, "-af", "volumedetect",
         "-f", "null", "-"],
        capture_output=True, text=True,
    )
    err = proc.stderr or ""
    mean_m = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", err)
    max_m = re.search(r"max_volume:\s*(-?[\d.]+)\s*dB", err)
    mean_db = float(mean_m.group(1)) if mean_m else -91.0
    max_db = float(max_m.group(1)) if max_m else -91.0

    # silence scan over the whole file (segments >= 8 s below -35 dB)
    proc2 = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", path,
         "-af", "silencedetect=n=-35dB:d=8", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    err2 = proc2.stderr or ""
    silent = 0.0
    start = None
    for m in re.finditer(r"silence_(start|end):\s*([\d.]+)", err2):
        if m.group(1) == "start":
            start = float(m.group(2))
        else:
            if start is not None:
                silent += max(0.0, float(m.group(2)) - start)
                start = None
    if start is not None:
        silent += max(0.0, duration - start)
    frac = (silent / duration) if duration > 0 else 1.0

    reasons = []
    if max_db <= min_max_db:
        reasons.append("max_volume %.1f dB (inaudible)" % max_db)
    if mean_db <= min_mean_db:
        reasons.append("mean_volume %.1f dB (near-silent)" % mean_db)
    if frac > max_silent_fraction:
        reasons.append("silent %.0f%% of the clip" % (100.0 * frac))
    return {
        "ok": not reasons,
        "reason": "; ".join(reasons),
        "mean_volume_db": mean_db,
        "max_volume_db": max_db,
        "silent_fraction": round(frac, 3),
        "duration_seconds": duration,
    }


def make_test_wav(path, seconds=30.0) -> str:
    """A sine test tone, only for the selftest mode."""
    proc = subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi",
            "-i", "sine=frequency=440:duration=%d" % int(seconds),
            "-ar", "32000", "-ac", "2",
            "-c:a", "pcm_s16le", path,
        ],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError("test wav failed: %s" % proc.stderr[-500:])
    return path
