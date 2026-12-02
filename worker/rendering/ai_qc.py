"""AI quality control for rendered videos (Sigurd, 02.12.2026).

The deterministic ffmpeg checks (audio_qc, qc_clip, country tag filter)
stay as a cheap pre-filter. THIS module is the semantic gate: a
multimodal model WATCHES sampled frames of the reel and LISTENS to the
audio, and decides whether what is on screen and in the sound actually
makes sense for the song. An explicit "fail" verdict blocks the
YouTube upload; the queue item stays undone and the next run retries
with different footage (see qc_failures in ANTHEM_QUEUE.json).

Sigurd, 02.12.2026 (later order, BINDING): the worker makes NO paid
La Plateforme API calls — no MISTRAL_API_KEY secret, no Drive-key
fallback. The semantic QC (watching frames / listening to audio) is
done by the Vibe automation ITSELF at recipe-prep time, with its native
vision (free, not his Mistral account): one frame per candidate clip is
checked for relevance before the clip enters ANTHEM_RECIPES.json, and the
audio is verified against Commons metadata + known lyrics. The worker
executes the recipe mechanically; only the deterministic ffmpeg checks
run here.

The API path below is dead code kept for reference; it only runs if
AI_QC_USE_API=1 is explicitly set. Set AI_QC_STRICT=1 to also block on
API errors (default: errors are logged but non-blocking).
"""
import base64
import json
import os
import re
import subprocess

API_BASE = "https://api.mistral.ai/v1"

# Expected sung language per country, used by the audio judge.
EXPECTED_LANGUAGE = {
    "france": "fr", "united kingdom": "en", "england": "en",
    "scotland": "en", "ireland": "en", "wales": "en", "australia": "en",
    "united states": "en", "canada": "en", "new zealand": "en",
    "germany": "de", "east germany": "de", "austria": "de",
    "switzerland": "de", "russia": "ru", "soviet union": "ru",
    "ukraine": "uk", "belarus": "be", "italy": "it", "spain": "es",
    "portugal": "pt", "poland": "pl", "netherlands": "nl",
    "denmark": "da", "sweden": "sv", "norway": "no", "finland": "fi",
    "iceland": "is", "greece": "el", "china": "zh", "japan": "ja",
    "south korea": "ko", "north korea": "ko", "india": "hi",
    "turkey": "tr", "esperanto": "eo", "bulgaria": "bg",
    "hungary": "hu", "czechia": "cs", "vietnam": "vi",
    "indonesia": "id", "georgia": "ka", "lithuania": "lt",
    "latvia": "lv", "nepal": "ne", "mongolia": "mn", "mexico": "es",
    "argentina": "es", "brazil": "pt", "chile": "es", "colombia": "es",
    "peru": "es", "cuba": "es", "israel": "he", "egypt": "ar",
    "south africa": "en", "nigeria": "en", "kenya": "en",
    "ethiopia": "am", "pakistan": "ur", "bangladesh": "bn",
    "thailand": "th", "philippines": "en", "malaysia": "ms",
    "singapore": "en", "iran": "fa", "iraq": "ar", "afghanistan": "fa",
}


_DRIVE_KEY_CACHE = None


def _key_from_drive():
    """Fallback (Sigurd, 02.12.2026): when no MISTRAL_API_KEY secret is
    bound to the deployment, read the key from the credentials addendum
    in Drive ("EE Music - credentials - Mistral keys ..."), which the
    worker can read via drive_refresh_token. The automation runner then
    performs the AI QC without any Studio-side secret."""
    global _DRIVE_KEY_CACHE
    if _DRIVE_KEY_CACHE:
        return _DRIVE_KEY_CACHE
    try:
        import re
        import tempfile
        from worker.integrations import drive_client
        dc = drive_client.DriveWriter()
        r = dc.session.get(
            drive_client.API + "/files",
            params={"q": "name contains 'Mistral keys' and trashed = false",
                    "fields": "files(id,name,mimeType,size)",
                    "pageSize": 20, "supportsAllDrives": "true"},
            timeout=60)
        r.raise_for_status()
        files = r.json().get("files", [])
        target = None
        for f in sorted(files, key=lambda x: x.get("name", "")):
            if (f.get("name") or "").startswith("EE Music"):
                target = f
                break
        if target is None and files:
            target = files[-1]
        if not target:
            return ""
        dest = tempfile.mktemp(suffix=".md")
        dc.download_file(target["id"], dest)
        with open(dest, encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        key = ""
        for line in text.splitlines():
            if "RECOMMENDED" in line:
                cands = re.findall(r"`([^`]+)`", line)
                cands = [c.strip() for c in cands
                         if re.fullmatch(r"[A-Za-z0-9_-]{16,}", c.strip())]
                if cands:
                    key = cands[-1]
                break
        _DRIVE_KEY_CACHE = key
        return key
    except Exception:
        return ""


def credentials_available():
    return bool(_key())


def _key():
    # Sigurd 02.12 (binding): no Drive-key fallback — the worker must
    # never call api.mistral.ai on Sigurd's account. Env-only, and the
    # deployment binds no such secret, so this is empty in practice.
    return os.environ.get("MISTRAL_API_KEY", "").strip()


def _model(env_name, default):
    return os.environ.get(env_name, "").strip() or default


def _strict():
    return os.environ.get("AI_QC_STRICT", "").strip().lower() in (
        "1", "true", "yes")


def _error_result(stage, exc):
    """API/infrastructure error: logged, blocks only in strict mode."""
    return {
        "ok": not _strict(),
        "blocking": _strict(),
        "stage": stage,
        "error": "%s: %s" % (type(exc).__name__, str(exc)[:300]),
    }


def _parse_json(text):
    if not text:
        raise ValueError("empty model output")
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("no JSON object in output: %r" % (text[:200]))
    return json.loads(m.group(0))


def _chat_json(messages, model, max_tokens=900):
    import requests
    r = requests.post(
        API_BASE + "/chat/completions",
        headers={
            "Authorization": "Bearer " + _key(),
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        },
        timeout=240,
    )
    r.raise_for_status()
    data = r.json()
    content = ((data.get("choices") or [{}])[0]
               .get("message", {}).get("content", ""))
    if isinstance(content, list):  # some models return content blocks
        content = "".join(
            b.get("text", "") for b in content if isinstance(b, dict))
    return _parse_json(content)


def extract_frames(video_path, out_dir, count=10, width=640):
    """Sample `count` frames evenly across the video as small JPEGs.

    Returns [(path, t_seconds)]. ffmpeg failures skip that frame.
    """
    from worker.rendering.video import probe_duration_seconds
    os.makedirs(out_dir, exist_ok=True)
    duration = probe_duration_seconds(video_path)
    n = max(1, min(int(count), max(1, int(duration))))
    frames = []
    for i in range(n):
        t = duration * (i + 0.5) / float(n)
        dest = os.path.join(out_dir, "frame_%02d.jpg" % i)
        proc = subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-ss", "%.2f" % t, "-i", video_path,
            "-frames:v", "1",
            "-vf", "scale=%d:-2" % width,
            "-q:v", "5",
            dest,
        ], capture_output=True, text=True)
        if (proc.returncode == 0 and os.path.exists(dest)
                and os.path.getsize(dest) > 0):
            frames.append((dest, round(t, 1)))
    return frames


VISION_SYSTEM = (
    "You are the strict quality-control reviewer for the YouTube channel "
    "'Essays Europa Music', which publishes national anthems and famous "
    "public-domain songs over real-world stock footage. You judge ONLY "
    "whether the video content makes sense for the song. Output ONLY a "
    "valid JSON object, no markdown fences, no commentary."
)


def _vision_prompt(context, n_frames):
    return (
        "Music video under review.\n"
        "Title: %s\n"
        "Country/origin: %s\n"
        "Kind: %s\n"
        "Subtitle: %s\n"
        "Audio source: %s\n"
        "\n"
        "%d frames sampled evenly across the video follow, each labelled "
        "with its timestamp in seconds.\n"
        "\n"
        "PASS only if the footage plausibly makes sense for this song: the "
        "right country or region (landmarks, landscapes, cities, flags, "
        "crowds at national events, historical scenes) or clearly thematic "
        "footage (e.g. world flags for an international song). For solemn "
        "anthems prefer dignified imagery, but do not fail merely for "
        "mood. FAIL if the footage shows a clearly different country or "
        "region, is irrelevant to the song, or contains broken frames: "
        "black screens, frozen garbage, watermarks, burned-in text or "
        "logos, ads.\n"
        "\n"
        'Return ONLY JSON: {"verdict": "pass"|"fail", "relevance": 1-10, '
        '"issues": ["short concrete problem", ...], "summary": "one '
        'sentence"}'
        % (context.get("title"), context.get("country"),
           context.get("kind"), context.get("subtitle"),
           context.get("audio_file"), n_frames)
    )


def vision_qc(frames, context, model=None):
    """frames: [(path, t_seconds)]. Returns a verdict dict, never raises."""
    model = model or _model("AI_QC_VISION_MODEL", "mistral-large-latest")
    try:
        if not frames:
            return {"ok": False, "blocking": True, "stage": "vision",
                    "error": "no frames could be extracted from the reel"}
        content = [{"type": "text",
                    "text": _vision_prompt(context, len(frames))}]
        for path, t in frames:
            with open(path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("ascii")
            content.append({
                "type": "image_url",
                "image_url": {"url": "data:image/jpeg;base64," + b64},
            })
            content.append({"type": "text", "text": "frame at %.1fs" % t})
        out = _chat_json([
            {"role": "system", "content": VISION_SYSTEM},
            {"role": "user", "content": content},
        ], model)
        verdict = str(out.get("verdict", "")).strip().lower()
        try:
            relevance = int(out.get("relevance"))
        except (TypeError, ValueError):
            relevance = None
        ok = verdict == "pass" and (relevance is None or relevance >= 6)
        return {
            "ok": ok,
            "blocking": True,
            "stage": "vision",
            "verdict": verdict,
            "relevance": relevance,
            "issues": out.get("issues") or [],
            "summary": out.get("summary") or "",
            "model": model,
            "frames": len(frames),
        }
    except Exception as exc:  # noqa: BLE001 - QC must never crash a render
        return _error_result("vision", exc)


def _transcribe(audio_path, workdir, max_excerpts=2, excerpt_seconds=60.0,
                model=None):
    """Transcribe up to `max_excerpts` excerpts with a Mistral audio
    model. Returns the combined transcript text (may be empty), or None
    if the transcription endpoint failed entirely."""
    import requests
    from worker.rendering.video import probe_duration_seconds
    os.makedirs(workdir, exist_ok=True)
    model = model or _model("AI_QC_AUDIO_MODEL", "voxtral-mini-latest")
    duration = probe_duration_seconds(audio_path)
    offsets = [0.0]
    if duration > excerpt_seconds * 2 and max_excerpts >= 2:
        offsets.append(max(0.0, duration / 2.0 - excerpt_seconds / 2.0))
    texts = []
    saw_any = False
    for i, off in enumerate(offsets[:max_excerpts]):
        mp3 = os.path.join(workdir, "qc_excerpt_%d.mp3" % i)
        subprocess.run([
            "ffmpeg", "-y", "-v", "error",
            "-ss", "%.1f" % max(0.0, off), "-t", "%.1f" % excerpt_seconds,
            "-i", audio_path, "-ac", "1", "-ar", "16000",
            "-b:a", "32k", mp3,
        ], capture_output=True)
        if not (os.path.exists(mp3) and os.path.getsize(mp3) > 0):
            continue
        saw_any = True
        with open(mp3, "rb") as f:
            r = requests.post(
                API_BASE + "/audio/transcriptions",
                headers={"Authorization": "Bearer " + _key()},
                files={"file": ("excerpt.mp3", f, "audio/mpeg")},
                data={"model": model},
                timeout=240,
            )
        r.raise_for_status()
        texts.append(str((r.json() or {}).get("text") or ""))
    if not saw_any:
        return None
    return "\n".join(t for t in texts if t).strip()


def audio_qc(audio_path, context, workdir):
    """Listen to the audio via a transcription model + LLM judge.
    Returns a verdict dict, never raises."""
    text_model = _model("AI_QC_TEXT_MODEL", "mistral-small-latest")
    audio_model = _model("AI_QC_AUDIO_MODEL", "voxtral-mini-latest")
    try:
        transcript = _transcribe(audio_path, workdir, model=audio_model)
        if transcript is None:
            return _error_result("audio", RuntimeError(
                "transcription produced no excerpts"))
        lang = EXPECTED_LANGUAGE.get(
            (context.get("country") or "").strip().lower())
        prompt = (
            "You are reviewing the AUDIO of a music video for the YouTube "
            "channel 'Essays Europa Music'.\n"
            "Expected piece: \"%s\" — %s of %s.\n"
            "Expected sung language: %s.\n"
            "Audio source file: %s\n\n"
            "Transcript of audio excerpts (ASR; may be empty for "
            "instrumental music):\n\"\"\"\n%s\n\"\"\"\n\n"
            "Judge: (1) is the audio intelligible music (not noise, "
            "clipping or silence)? (2) if there are vocals, are they in "
            "the expected language (or plausibly another language of the "
            "same country)? (3) does the transcript look like lyrics of "
            "a song, not random speech? An empty transcript is acceptable "
            "ONLY if the piece is plausibly instrumental (marches, "
            "royal anthems); otherwise treat it as suspicious.\n"
            'Return ONLY JSON: {"verdict": "pass"|"fail", '
            '"intelligible": true|false, "language": "iso code or '
            "'instrumental'\", \"issues\": [...], \"summary\": \"...\"}"
            % (context.get("title"), context.get("kind"),
               context.get("country"), lang or "unknown",
               context.get("audio_file"), transcript[:4000] or "(empty)")
        )
        out = _chat_json([
            {"role": "system", "content": VISION_SYSTEM},
            {"role": "user", "content": prompt},
        ], text_model, max_tokens=500)
        verdict = str(out.get("verdict", "")).strip().lower()
        return {
            "ok": verdict == "pass",
            "blocking": True,
            "stage": "audio",
            "verdict": verdict,
            "intelligible": bool(out.get("intelligible")),
            "language": out.get("language"),
            "issues": out.get("issues") or [],
            "summary": out.get("summary") or "",
            "transcript_chars": len(transcript),
            "audio_model": audio_model,
            "text_model": text_model,
        }
    except Exception as exc:  # noqa: BLE001
        return _error_result("audio", exc)


def qc_render(reel_path, audio_path, context, workdir, max_frames=10):
    """Full AI QC gate for one render: watch the reel, listen to the
    audio. Returns {"ok": bool, "blocking": bool, "vision": {...},
    "audio": {...}}. ok=False means: do not publish this attempt."""
    if os.environ.get("AI_QC_USE_API", "").strip().lower() not in ("1", "true", "yes"):
        return {"ok": True, "skipped": True, "blocking": False,
                "reason": "semantic API QC disabled (Sigurd 02.12: no paid Mistral API calls); footage/audio pre-verified in the recipe by the automation"}
    if not credentials_available():
        return {"ok": True, "skipped": True, "blocking": False,
                "reason": "MISTRAL_API_KEY not bound to deployment"}
    frames = extract_frames(
        reel_path, os.path.join(workdir, "qc_frames"), count=max_frames)
    vision = vision_qc(frames, context)
    audio = audio_qc(audio_path, context,
                     os.path.join(workdir, "qc_audio"))
    ok = bool(vision.get("ok")) and bool(audio.get("ok"))
    return {
        "ok": ok,
        "blocking": True,
        "vision": vision,
        "audio": audio,
        "frames": len(frames),
    }
