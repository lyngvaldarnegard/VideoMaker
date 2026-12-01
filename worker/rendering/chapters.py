"""Chapter timestamps computed from the actual WAV master durations."""
import wave


def wav_duration_seconds(path: str) -> float:
    with wave.open(path, "rb") as w:
        return w.getnframes() / float(w.getframerate())


def fmt_hms(seconds: float) -> str:
    s = int(round(seconds))
    h = s // 3600
    m = (s % 3600) // 60
    sec = s % 60
    return f"{h}:{m:02d}:{sec:02d}"


def build_chapters(tracks):
    """tracks: list of (title, duration_seconds) in album order.

    Returns dict with chapter lines "H:MM:SS Title" (first at 0:00:00,
    as YouTube chapters require) and the total album length.
    """
    chapters = []
    t = 0.0
    for title, dur in tracks:
        chapters.append({"time": fmt_hms(t), "title": title, "seconds": dur})
        t += dur
    return {"chapters": chapters, "total_seconds": t}


def chapter_lines(chapters) -> list:
    return [f"{c['time']} {c['title']}" for c in chapters]
