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
