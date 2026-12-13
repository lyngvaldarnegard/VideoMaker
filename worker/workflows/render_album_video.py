"""Album-video pipeline for Etesiai Echo.

One workflow, four modes:
  - selftest: exercises ffmpeg + footage + chapters in the container,
    no Drive/YouTube/Pexels access needed.
  - scan: walk the Drive album tree; render albums that carry a
    RENDER.json marker but no video yet; retry YouTube uploads for
    rendered albums whose upload failed (e.g. quota). Then refill the
    10-day scheduled buffer (SCHEDULE.json): render + schedule
    anthem/song uploads at the next free 12:00 Oslo slots.
  - render_album: render one explicit album folder (marker or
    markerless WAV folder).
  - anthem: render one explicit country's national anthem, or the
    next one in the queue.

BINDING: every video is real moving footage (Pexels or Pixabay
clips), never a still image or photo slideshow. Without footage the
render is SKIPPED with a reason, never rendered as a still.

Deliverable order per binding spec: MP4 -> Drive folder FIRST
(quota-independent archive), then YouTube (best effort, retried on
later runs). Scheduling model (Sigurd, 01.12): the channel always
keeps SCHEDULE_TARGET_DAYS videos scheduled ahead via publishAt;
each scan renders up to MAX_SCHEDULED_RENDERS_PER_RUN queue items
until the buffer is full.

NOTE: this module is loaded inside the workflow sandbox. Every import
that touches the outside world (requests, google, subprocess, file
I/O) happens INSIDE the activity implementations, never at module top.
"""
import asyncio
import os
from datetime import timedelta
from typing import Optional

from pydantic import BaseModel
from mistralai.workflows import workflow, activity

try:
    from mistralai.workflows import activity_heartbeat
except ImportError:  # pragma: no cover - older SDK: progress events off
    activity_heartbeat = None


def _hb(info):
    """Best-effort progress heartbeat (CUSTOM_TASK_IN_PROGRESS events).

    Never raises: a failed heartbeat must not abort a render.
    """
    if activity_heartbeat is None:
        return
    try:
        activity_heartbeat(info)
    except Exception:
        pass

THEME_LABELS = {
    "lofi": "Lo-Fi",
    "ambient": "Ambient",
    "piano": "Piano",
    "neoclassical": "Neo-Classical",
    "synthwave": "Synthwave",
    "jazz": "Jazz",
    "baroque": "Baroque",
    "chiptune": "Chiptune",
}

THEME_FOOTAGE_QUERIES = {
    "lofi": [
        "rainy city night", "city night rain window",
        "cozy study room", "night traffic rain",
    ],
    "ambient": [
        "clouds timelapse", "ocean waves slow",
        "misty mountains", "northern lights",
    ],
    "piano": [
        "autumn leaves falling", "rain on window",
        "piano closeup", "forest path",
    ],
    "neoclassical": [
        "candlelight", "old library",
        "marble architecture", "chandelier",
    ],
    "synthwave": [
        "neon city night", "retro sunset",
        "tokyo night neon", "laser lights",
    ],
    "jazz": [
        "jazz club", "vinyl record spinning",
        "night city reflections", "saxophone player",
    ],
    "baroque": [
        "baroque palace", "cathedral interior",
        "orchestra performance", "ornate architecture",
    ],
    "chiptune": [
        "arcade neon", "retro computer",
        "game center", "neon lights loop",
    ],
    "default": [
        "night city", "nature aerial",
        "ocean waves", "clouds timelapse",
    ],
}

# Per-country footage tag tokens (Sigurd, 02.12.2026): Pixabay's fuzzy
# search returned wrong-country clips for "united states ..." queries
# (Ukrainian flag clips, UK beaches, a UAE mosque, a Brazil lighthouse
# — 16 of 22 clips in Battle Hymn were wrong). Every anthem/song clip
# must carry one of the country's tokens in its tags, else it is
# skipped. Default: the country name itself.
COUNTRY_FOOTAGE_TOKENS = {
    "united states": ["united states", "usa", "america", "american",
                      "stars and stripes", "washington", "new york",
                      "capitol", "white house", "manhattan",
                      "golden gate", "mount rushmore", "las vegas",
                      "hawaii", "texas", "california", "chicago",
                      "yosemite", "yellowstone", "statue of liberty",
                      "liberty", "grand canyon", "san francisco"],
    "united kingdom": ["united kingdom", "uk", "england", "scotland",
                       "wales", "britain", "british", "london"],
    "china": ["china", "chinese", "beijing", "shanghai"],
    "canada": ["canada", "canadian"],
    "south korea": ["south korea", "korea", "korean", "seoul"],
    "netherlands": ["netherlands", "holland", "dutch"],
    "denmark": ["denmark", "danish", "copenhagen"],
    "united arab emirates": ["united arab emirates", "uae", "dubai",
                             "abu dhabi"],
    "saudi arabia": ["saudi arabia", "saudi", "riyadh"],
    "russia": ["russia", "russian", "moscow", "siberia"],
    "soviet union": ["soviet", "ussr", "russia", "russian", "moscow",
                      "kremlin", "red square", "lenin", "st petersburg",
                      "saint petersburg", "winter palace", "hermitage"],
    "east germany": ["germany", "german", "berlin", "east germany", "gdr",
                     "brandenburg", "dresden", "leipzig"],
    "esperanto": ["esperanto", "international", "world", "globe", "earth",
                  "united nations", "map"],
    "mexico": ["mexico", "mexican", "mexico city", "maya", "aztec"],
    "spain": ["spain", "spanish", "madrid", "barcelona", "seville"],
    "italy": ["italy", "italian", "rome", "venice", "naples", "milan",
              "florence", "sicily", "tuscany", "amalfi", "colosseum"],
    "germany": ["germany", "german", "berlin", "munich", "bavaria",
                "cologne", "hamburg", "dresden"],
    "ukraine": ["ukraine", "ukrainian", "kyiv", "kiev"],
    "hungary": ["hungary", "hungarian", "budapest"],
    "mongolia": ["mongolia", "mongolian", "ulaanbaatar", "ger", "steppe"],
    "bulgaria": ["bulgaria", "bulgarian", "sofia"],
    "vietnam": ["vietnam", "vietnamese", "hanoi", "saigon", "halong"],
    "indonesia": ["indonesia", "indonesian", "jakarta", "bali"],
    "georgia": ["georgia", "georgian", "tbilisi"],
    "lithuania": ["lithuania", "lithuanian", "vilnius"],
    "latvia": ["latvia", "latvian", "riga"],
    "nepal": ["nepal", "nepali", "nepalese", "kathmandu", "himalaya",
              "everest"],
    "czechia": ["czech", "czechia", "prague", "bohemia"],
    "sweden": ["sweden", "swedish", "stockholm", "gothenburg"],
}

# Extra per-country queries: long patriotic songs need 5+ minutes of
# country-tagged footage, and the base pool is thin after the tag
# filter. Only "united states" needed help so far.
COUNTRY_EXTRA_QUERIES = {
    "soviet union": [
        "red square moscow", "kremlin", "saint basil cathedral",
        "winter palace", "moscow metro", "lake baikal",
        "trans-siberian railway", "soviet monument",
    ],
    "east germany": [
        "berlin wall", "brandenburg gate", "dresden", "leipzig",
        "east berlin", "trabant",
    ],
    "esperanto": [
        "world map", "globe", "united nations", "international flags",
    ],
    "united states": [
        "united states flag", "american flag waving", "new york city",
        "statue of liberty", "washington dc", "grand canyon",
        "san francisco", "american countryside",
        "stars and stripes", "white house", "us capitol",
        "manhattan skyline", "golden gate bridge", "mount rushmore",
        "las vegas strip", "hawaii beach", "chicago skyline",
        "yosemite national park", "yellowstone", "texas desert",
        "california coast", "washington monument", "brooklyn bridge",
    ],
}


def _country_footage_tokens(country_name):
    key = (country_name or "").strip().lower()
    if not key:
        return None
    return COUNTRY_FOOTAGE_TOKENS.get(key, [key])

GENERIC_TAGS = [
    "study music", "focus music", "chill music", "instrumental",
    "music for studying", "background music", "relaxing music",
]

ANTHEM_FOLDER_NAME = "Anthems"
ANTHEM_QUEUE_FILE = "ANTHEM_QUEUE.json"
ANTHEM_RECIPES_FILE = "ANTHEM_RECIPES.json"
ANTHEM_CATALOG_FILE = "ANTHEM_CATALOG.json"
ANTHEM_LOG_PREFIX = "ANTHEM_RENDER - "

# --------------------------------------------------------------- clip screen
# Sigurd, 12.12.2026 (BINDING, chat): deterministic recipe-clip screening.
# The 08-12.12 anthem videos contained wrong-country footage (European
# Ferris wheel + cruise ship in Morocco, Seoul clips in Bangladesh, a
# Paris clip and a 3D USA render recycled across many countries) because
# the worker trusted the AI recipe's "frame_check" verdicts, which were
# fabricated. From now on NOTHING is rendered from a recipe without
# passing this screen; a recipe with fewer than 10 CLEAN clips fails the
# item (qc_failures) instead of rendering defective footage.
CLIP_SCREEN_RENDER_USER_RE = r"blender|3d|render|cgi|octane|unreal|animate"
CLIP_SCREEN_RENDER_NOTE_RE = r"\b(3d|render|cgi|animation|animated|digital)\b"


def _screen_recipe_clips(country, clips, block_ids, footage_fallback=False):
    """Deterministic screen of AI-recipe clips against the target country.

    A clip is CLEAN only if all of these hold:
      - its id is not in the RENDER_CLIPS.json blocklist (block_ids)
      - its uploader name does not look like a 3D/CGI account
      - its note does not describe a render/animation
      - its note mentions no place owned by another country
      - it HAS a note at all (unverifiable footage is not clean)

    12.12.2026 (BINDING, chat: «the exact same clip being used several
    times»): DUPLICATE rules are also enforced, on top of the per-clip
    screen. Rule 16: the exact (id,start) segment may never appear twice,
    not even for footage_fallback recipes. Rule 17: one source clip id may
    be used at most twice, and never in adjacent segments, UNLESS the
    recipe is explicitly flagged "footage_fallback": true (the
    little-footage case). Any duplicate violation hard-fails the recipe
    (ok=False) even when enough clips are otherwise clean.
    Returns {"ok": bool, "clean": n, "faults": [...]}.
    """
    import re
    from worker.rendering.clip_places import PLACES

    def _clip_key(rc):
        """Clip identity for the duplicate rules: Pixabay recipes use
        "id", Commons recipes use "file"/"url" (12.12: the Daloy and
        Angola duplicates hid behind missing "id" keys)."""
        cid = rc.get("id")
        if cid is None:
            cid = rc.get("file") or rc.get("url")
        return cid

    country = str(country or "").strip().lower()
    faults = []
    clean = 0
    for i, rc in enumerate(clips or []):
        cid = _clip_key(rc)
        user = str(rc.get("user") or "").lower()
        note = str(rc.get("note") or "").lower()
        where = ["clip#%s" % cid]
        if cid is not None and cid in (block_ids or set()):
            faults.append("%s: blocklisted render clip" % where)
            continue
        if re.search(CLIP_SCREEN_RENDER_USER_RE, user):
            faults.append("%s: render-suspect uploader '%s'" % (where, user))
            continue
        if not note:
            faults.append("%s: NO note - clip unverifiable, rejected" % where)
            continue
        if re.search(CLIP_SCREEN_RENDER_NOTE_RE, note):
            faults.append("%s: render/animation note '%s'" % (where, note[:60]))
            continue
        foreign = None
        for token, owner in PLACES.items():
            if (re.search(r"(?<!\w)" + re.escape(token) + r"(?!\w)", note)
                    and str(owner).strip().lower() != country):
                foreign = (token, owner)
                break
        if foreign:
            faults.append("%s: foreign place '%s' belongs to %s, not %s"
                          % (where, foreign[0].strip(), foreign[1], country))
            continue
        clean += 1

    # 12.12.2026 duplicate rules (rule 16/17, see docstring). These are
    # HARD fails: a recipe with duplicate segments never renders, even if
    # the per-clip screen found enough clean footage. Ordinary per-clip
    # faults keep the old "<10 clean fails" bar.
    dup_faults = []
    id_counts = {}
    segment_counts = {}
    for rc in clips or []:
        cid = _clip_key(rc)
        if cid is None:
            continue
        id_counts[cid] = id_counts.get(cid, 0) + 1
        pk = (cid, rc.get("start"))
        segment_counts[pk] = segment_counts.get(pk, 0) + 1
    for cid, n in id_counts.items():
        if n > 2 and not footage_fallback:
            dup_faults.append("clip#%s: same source clip used %dx - rule "
                              "17 violation (max 2 uses unless "
                              "footage_fallback)" % (cid, n))
    for (cid, st), n in segment_counts.items():
        if n > 1:
            dup_faults.append("clip#%s: exact duplicate segment (id,start)"
                              "=(%s,%s) x%d - rule 16 violation"
                              % (cid, cid, st, n))
    if not footage_fallback:
        prev = None
        for i, rc in enumerate(clips or []):
            cid = _clip_key(rc)
            if cid is not None and i > 0 and cid == prev:
                dup_faults.append("clip#%s: adjacent segments from the "
                                  "same source clip - rule 17 violation "
                                  "(needs footage_fallback)" % cid)
            prev = cid
    faults.extend(dup_faults)
    return {"ok": clean >= 10 and not dup_faults, "clean": clean,
            "n_clips": len(clips or []), "faults": faults}


CLIP_SCREEN_MIN_CLEAN = 10

# ---------------------------------------------------------- /end clip screen


# Curated catalog entries (Sigurd, 02.12.2026): these countries' Wikidata
# anthem items carry no P51 audio, so the SPARQL catalog skipped them
# entirely — China (#2 by GDP) never rendered. Verified recordings on
# Wikimedia Commons; merged in on every catalog read (cache or fresh).
ANTHEM_CATALOG_OVERRIDES = {
    "China": {
        "country": "China",
        "anthem": "March of the Volunteers",
        "audio_file": "File:March of the Volunteers (Pathe Records - 1935).ogg",
    },
    "United Kingdom": {
        "country": "United Kingdom",
        "anthem": "God Save the King",
        "audio_file": "File:United States Navy Band - God Save the Queen.oga",
    },
    "Spain": {
        "country": "Spain",
        "anthem": "Marcha Real",
        "audio_file": "File:Marcha Real-Royal March by US Navy Band.ogg",
    },
    "Netherlands": {
        "country": "Netherlands",
        "anthem": "Wilhelmus",
        "audio_file": "File:United States Navy Band - Het Wilhelmus.ogg",
    },
    "Denmark": {
        "country": "Denmark",
        "anthem": "Der er et yndigt land",
        "audio_file": "File:Der er et yndigt land.ogg",
    },
}

# Scheduled buffer (Sigurd, 01.12; target 10 days from 02.12): the channel always has
# SCHEDULE_TARGET_DAYS videos scheduled ahead (publishAt). When the
# buffer is short, the scan refills it from the anthem/song queue; when
# full, scans idle. Replaces the old one-video-per-day rule.
# Sigurd, 02.12 PUSH MODE: the channel is unverified until ~January, so
# the buffer is widened to cover December + January with national
# anthems at full speed (one publishAt slot per day). After the channel
# is phone-verified (youtube.com/verify), revert SCHEDULE_TARGET_DAYS
# to 10 — the old buffer+albums routine.
SCHEDULE_FILE = "SCHEDULE.json"
SCHEDULE_TARGET_DAYS = 65
SCHEDULE_PUBLISH_HOUR = 12          # Oslo, per scheduled slot
MAX_SCHEDULED_RENDERS_PER_RUN = 4   # quota safety per scan run
ANTHEM_CATALOG_MAX_AGE_SECONDS = 7 * 86400

# Famous patriotic/folk songs (PD compositions, freely licensed
# recordings verified on Commons 01.12.2026). Interleaved into the
# daily queue: one song per three sovereign-state anthems, after the
# first three GDP-ranked anthems. Done-keys carry a "song: " prefix.
FAMOUS_SONGS = [
    {
        # Sigurd, 02.12: the OLD 1908 Edison Amberol recording (Frank C.
        # Stanley & Elise Stevenson) that the song's Wikipedia pages
        # feature — not the modern USAFB band recording used before.
        "key": "Battle Hymn of the Republic",
        "country": "United States",
        "subtitle": "American patriotic song",
        "audio_file": "File:Battle Hymn of the Republic, Frank C. Stanley, Elise Stevenson.ogg",
    },
    {
        "key": "Rule, Britannia!",
        "country": "United Kingdom",
        "subtitle": "British patriotic song",
        "audio_file": "File:'Rule, Britannia!' (United States Army Strings).oga",
    },
    {
        "key": "Waltzing Matilda",
        "country": "Australia",
        "subtitle": "Australian bush ballad",
        "audio_file": "File:Marie-Cowans-Waltzing-Matilda-Wiki.flac",
    },
    {
        "key": "Auld Lang Syne",
        "country": "Scotland",
        "subtitle": "Scottish folk song",
        "audio_file": "File:Auld Lang Syne - U.S. Army Band.ogg",
    },
    {
        "key": "Amazing Grace",
        "country": "United States",
        "subtitle": "Christian hymn",
        "audio_file": "File:Amazing Grace - Concert Band - United States Air Force Reserve Band.mp3",
    },
    {
        "key": "Danny Boy",
        "country": "Ireland",
        "subtitle": "Irish ballad",
        "audio_file": "File:Londonderry Air.ogg",
    },
    {
        "key": "Greensleeves",
        "country": "England",
        "subtitle": "English folk song",
        "audio_file": "File:Greensleeves.ogg",
    },
    {
        "key": "Kalinka",
        "country": "Russia",
        "subtitle": "Russian folk song",
        "audio_file": "File:Kalinka.ogg",
    },
]

# Bastille Day collection (Sigurd, 02.12.2026; France anthem moved to the normal daily flow 05.12.2026): the French anthem video
# uses the FULL 1907 Pathé phono-cinéthéâtre film (Georges Mendel /
# singer Jean Noté, Commons PD File:La Marseillaise (1907).webm) via the
# Drive overrides "France - footage.mp4" + "France - audio.mp3" in the
# Anthems folder — verified 02.12 (the 01.12 render paired the 162 s film
# with a 79 s Commons ogg and showed only the first half). Pixabay stock
# queries stay in the list for every other France item; a recipe with
# clips takes precedence over the per-country override (see below).
# French patriotic songs are queued with target_date so they render and
# publish around 14 July 2027. Items with a target_date become eligible
# only SCHEDULE_TARGET_DAYS days before it (see _item_not_before) and
# publish on the target date itself (see _slot_on_or_after).
BASTILLE_DAY = "2027-07-14"

ANTHEM_TARGET_DATES = {
    # France removed 05.12.2026 (Sigurd): treat France as a normal country in the
    # anthem list — the anthem publishes in the daily GDP flow. Bastille Day
    # 2027-07-14 remains only for the French patriotic SONGS below.
}

# PD / freely licensed recordings verified on Wikimedia Commons
# 02.12.2026 (license + duration checked via the Commons API).
FRENCH_PATRIOTIC_SONGS = [
    {
        "key": "Le Chant du départ",
        "country": "France",
        "subtitle": "French revolutionary song (1794)",
        "audio_file": "File:Le Chant du Départ Chant patriotique Georges THILL Musique de la Garde Républicaine.ogg",
        "target_date": BASTILLE_DAY,
    },
    {
        "key": "La Régiment de Sambre et Meuse",
        "country": "France",
        "subtitle": "French patriotic song, Enrico Caruso 1912",
        "audio_file": "File:CarusoPlanquette-LaRegimentDeSambreEtMeuse.ogg",
        "target_date": BASTILLE_DAY,
    },
    {
        "key": "Le Chant des partisans",
        "country": "France",
        "subtitle": "French Resistance song (1943)",
        "audio_file": "File:Le Chant Des Partisans.ogg",
        "target_date": BASTILLE_DAY,
    },
    {
        "key": "La Madelon",
        "country": "France",
        "subtitle": "French patriotic song (WWI)",
        "audio_file": "File:Fundación Joaquín Díaz - ATO 00593 14.ogg",
        "target_date": BASTILLE_DAY,
    },
]


# More famous songs (Sigurd, 02.12.2026): famous songs with Wikipedia/
# Commons presence that were missing from the list, the USSR and GDR
# anthems, Bella Ciao, and ALL Internationale translations found as
# audio files on the Wikipedia article / Commons (verified PD/CC via
# the Commons API 02.12.2026). BINDING RULE (Sigurd, 02.12): only
# Commons-verified freely licensed audio is used — Sigurd's own
# downloads (ussr_eng.mp3, Auferstanden instrumental, Marc Ogeret,
# German Internationale) are NOT verified copyright-free and are NOT used;
# no Commons-verified English USSR anthem or Swedish Bella Ciao exists,
# so those entries are dropped. "audio_override" remains supported for
# future Commons-sourced Drive files with an exact name.
FAMOUS_SONGS_EXTRA = [
    # --- USSR / GDR anthems (Sigurd, 02.12) ---
    {
        # Commons file linked on the Wikipedia article (PD verified).
        # No Commons-verified ENGLISH recording exists (checked 02.12),
        # so per Sigurd's rule there is no English entry.
        "key": "State Anthem of the USSR",
        "country": "Soviet Union",
        "subtitle": "Soviet national anthem, 1944 Stalinist lyrics (PD)",
        "audio_file": "File:Gimn Sovetskogo Soyuza (1944 Stalinist lyrics).oga",
    },
    {
        "key": "Auferstanden aus Ruinen (GDR anthem)",
        "country": "East Germany",
        "subtitle": "Anthem of East Germany, vocal (PD)",
        "audio_file": "File:Auferstanden Aus Ruinen (Vocal).ogg",
    },
    # --- Bella Ciao (Sigurd, 02.12) ---
    {
        "key": "Bella Ciao (Italian)",
        "country": "Italy",
        "subtitle": "Italian partisan song",
        "audio_file": "File:Bella ciao, Representative Orchestra of Serbian Guards (ROG).ogg",
    },
    # --- Daloy Politsey (Sigurd, 05.12) - paired with the Russia anthem
    # video: two videos publishing at the SAME slot (recipe "same_slot_as") ---
    {
        "key": "Daloy Politsey (In Ale Gasn)",
        "country": "Russia",
        "subtitle": "Yiddish anarchist protest song (PD melody Ukhar-kupets); video uses Ukraine-war footage",
        "audio_override": "Daloy Politsey - audio.wav",
    },
    # --- The Internationale, all translations with audio on Wikipedia/Commons ---
    {"key": "The Internationale (French)", "country": "France",
     "subtitle": "Original French version (PD recording)",
     "audio_file": "File:L'internationale.ogg"},
    {"key": "The Internationale (German)", "country": "Germany",
     "subtitle": "German version (PD recording)",
     "audio_file": "File:Internationale-de.ogg"},
    {"key": "The Internationale (Dutch)", "country": "Netherlands",
     "subtitle": "Dutch version, oldest recording 1925",
     "audio_file": "File:De Internationale (oudste opname 1925).ogg"},
    {"key": "The Internationale (English)", "country": "United Kingdom",
     "subtitle": "English version",
     "audio_file": "File:The Internationale English Version - The International song.ogg"},
    {"key": "The Internationale (Chinese)", "country": "China",
     "subtitle": "Mandarin Chinese version",
     "audio_file": "File:Internationale-cmn (英特纳雄耐尔).ogg"},
    {"key": "The Internationale (Spanish)", "country": "Spain",
     "subtitle": "Spanish version",
     "audio_file": "File:Internationale-es.ogg"},
    {"key": "The Internationale (Italian)", "country": "Italy",
     "subtitle": "Italian version",
     "audio_file": "File:Internationale-it.ogg"},
    {"key": "The Internationale (Indonesian)", "country": "Indonesia",
     "subtitle": "Indonesian version",
     "audio_file": "File:Internationale-ind.ogg"},
    {"key": "The Internationale (Georgian)", "country": "Georgia",
     "subtitle": "Georgian version",
     "audio_file": "File:Internationale-ka.ogg"},
    {"key": "The Internationale (Lithuanian)", "country": "Lithuania",
     "subtitle": "Lithuanian version",
     "audio_file": "File:Internationale-lt.ogg"},
    {"key": "The Internationale (Latvian)", "country": "Latvia",
     "subtitle": "Latvian version",
     "audio_file": "File:Internationale-lv.ogg"},
    {"key": "The Internationale (Nepali)", "country": "Nepal",
     "subtitle": "Nepali version",
     "audio_file": "File:Internationale-ne (अन्तर्राष्ट्रिय).oga"},
    {"key": "The Internationale (Ukrainian)", "country": "Ukraine",
     "subtitle": "Ukrainian version",
     "audio_file": "File:Internationale-uk.ogg"},
    {"key": "The Internationale (Esperanto)", "country": "Esperanto",
     "subtitle": "Esperanto version",
     "audio_file": "File:La Internacio en Esperanto (audio only).ogg"},
    {"key": "The Internationale (Mongolian)", "country": "Mongolia",
     "subtitle": "Mongolian version",
     "audio_file": "File:The Internationale (Mongolian).ogg"},
    {"key": "The Internationale (Hungarian)", "country": "Hungary",
     "subtitle": "Hungarian version",
     "audio_file": "File:The Internationale - Hungarian.oga"},
    {"key": "The Internationale (Bulgarian)", "country": "Bulgaria",
     "subtitle": "Bulgarian version",
     "audio_file": "File:Интернационалът - The Internationale (Bulgarian).flac"},
    {"key": "The Internationale (Korean)", "country": "South Korea",
     "subtitle": "Korean version",
     "audio_file": "File:인터내셔널가 (1988년 노찾사 책 버전) - 가수 백자 -민중가요.mp3"},
    {"key": "The Internationale (Vietnamese)", "country": "Vietnam",
     "subtitle": "Vietnamese version",
     "audio_file": "File:Internationale-Vi.ogg"},
    {"key": "The Internationale (Czech)", "country": "Czechia",
     "subtitle": "Czech version",
     "audio_file": 'File:Internacionála - "The Internationale" Czech version.ogg'},
    {"key": "The Internationale (Russian, 1919)", "country": "Russia",
     "subtitle": "Russian version, 1919 recording",
     "audio_file": "File:Интернационал (1919).ogg"},
    {"key": "The Internationale (Russian, 1944 Toscanini)", "country": "Russia",
     "subtitle": "Russian version, Toscanini 1944",
     "audio_file": "File:Toscanini - The Internationale (Russian version, 1944).flac"},
    # --- Other famous PD songs with Commons recordings ---
    {"key": "America the Beautiful", "country": "United States",
     "subtitle": "American patriotic song",
     "audio_file": "File:America the Beautiful.ogg"},
    {"key": "The Stars and Stripes Forever", "country": "United States",
     "subtitle": "US national march, Sousa",
     "audio_file": "File:John Philip Sousa - Stars and Stripes Forever.ogg"},
    {"key": "Yankee Doodle", "country": "United States",
     "subtitle": "American patriotic song",
     "audio_file": "File:Yankee Doodle - Concert Band - United States Air Force Heritage of America Band.mp3"},
    {"key": "When Johnny Comes Marching Home", "country": "United States",
     "subtitle": "American Civil War song, 1898 recording",
     "audio_file": "File:When Johnny Comes Marching Home, 1898.oga"},
    {"key": "Shenandoah", "country": "United States",
     "subtitle": "American folk song",
     "audio_file": "File:Shenandoah.ogg"},
    {"key": "House of the Rising Sun", "country": "United States",
     "subtitle": "American folk/blues standard",
     "audio_file": "File:Anonimo - The House of the Rising Sun.ogg"},
    {"key": "Oh! Susanna", "country": "United States",
     "subtitle": "American minstrel/folk song",
     "audio_file": "File:Oh Susanna.ogg"},
    {"key": "When the Saints Go Marching In", "country": "United States",
     "subtitle": "American gospel hymn",
     "audio_file": "File:When the Saints Go Marching In.ogg"},
    {"key": "Swing Low, Sweet Chariot", "country": "United States",
     "subtitle": "African-American spiritual, Fisk Jubilee Singers 1909",
     "audio_file": "File:Swing Low, Sweet Chariot - Fisk Jubilee Singers (1909).mp3"},
    {"key": "Joy to the World", "country": "United States",
     "subtitle": "Christmas hymn, Isaac Watts",
     "audio_file": "File:Joy to the World.ogg"},
    {"key": "Happy Birthday to You", "country": "United States",
     "subtitle": "Birthday song (PD since 2016)",
     "audio_file": "File:Happy Birthday to You.ogg"},
    {"key": "Jingle Bells", "country": "United States",
     "subtitle": "Christmas song, USAF Band",
     "audio_file": "File:Jingle Bells (2020) - Starlifter and Roots in Blue - United States Air Force Band of Mid-America.mp3"},
    {"key": "Scarborough Fair", "country": "United Kingdom",
     "subtitle": "English folk song",
     "audio_file": "File:Scarborough Fair.ogg"},
    {"key": "Drunken Sailor", "country": "United Kingdom",
     "subtitle": "Sea shanty, Midshipmen Glee Club 1977",
     "audio_file": "File:\"Drunken Sailor\", performed by the Midshipmen Glee Club (1977).ogg"},
    {"key": "My Bonnie Lies over the Ocean", "country": "United Kingdom",
     "subtitle": "Scottish folk song, Haydn Quartet 1901",
     "audio_file": "File:My Bonnie lies over the ocean (Haydn Quartet, 1901).mp3"},
    {"key": "We Wish You a Merry Christmas", "country": "United Kingdom",
     "subtitle": "English Christmas carol",
     "audio_file": "File:Anonimo - We Wish You a Merry Christmas.ogg"},
    {"key": "Silent Night", "country": "Germany",
     "subtitle": "Christmas carol, choral",
     "audio_file": "File:Silent Night (choral).ogg"},
    {"key": "La Cucaracha", "country": "Mexico",
     "subtitle": "Mexican folk song",
     "audio_file": "File:La Cucaracha.ogg"},
    {"key": "Cielito Lindo", "country": "Mexico",
     "subtitle": "Mexican folk song",
     "audio_file": "File:Anonimo - Cielito lindo.ogg"},
    {"key": "La Paloma", "country": "Mexico",
     "subtitle": "Mexican habanera",
     "audio_file": "File:La Paloma (audio).ogg"},
    {"key": "Santa Lucia", "country": "Italy",
     "subtitle": "Neapolitan song",
     "audio_file": "File:Santa Lucia.ogg"},
    {"key": "O sole mio", "country": "Italy",
     "subtitle": "Neapolitan song",
     "audio_file": "File:O Sole Mio - 3 Welsh Tenors.ogg"},
]


class RenderParams(BaseModel):
    mode: str = "scan"              # selftest | scan | render_album | anthem | review_upload | reschedule
    root_folder_id: str = ""        # AI Music root, for scan and anthem
    album_folder_id: str = ""       # explicit album, for render_album
    country: str = ""               # explicit country or song, for anthem ("" = next in queue)
    max_albums: int = 1
    test_seconds: int = 0           # > 0: truncate render, skip all uploads


# ------------------------------------------------------------------ helpers

def _by_name(children, name):
    for c in children:
        if c["name"].lower() == name.lower():
            return c
    return None


def _wavs(children):
    return [
        c for c in children
        if c["name"].lower().endswith(".wav")
        and not c.get("mimeType") == "application/vnd.google-apps.folder"
    ]


def _mp4s(children):
    return [c for c in children if c["name"].lower().endswith(".mp4")]


def _cover_image_file(children):
    """Best-effort album cover for the YouTube thumbnail (Sigurd,
    01.12.2026: images are wanted as thumbnails): an image file in the
    album folder named like a cover. None -> caller falls back to the
    theme gradient PNG."""
    for c in children or []:
        mime = (c.get("mimeType") or "").lower()
        if mime not in ("image/png", "image/jpeg", "image/jpg"):
            continue
        name = (c.get("name") or "").lower()
        if "cover" in name or "artwork" in name or "front" in name:
            return c
    return None


def _write_thumbnail(workdir, seed, theme, children=None, drive=None):
    """Materialise a 1280x720 thumbnail PNG in workdir: the album's own
    cover image when the folder has one, else the procedural gradient.
    Returns (path, source)."""
    import os
    from worker.rendering import cover

    thumb = os.path.join(workdir, "thumb.png")
    if children is not None and drive is not None:
        cover_file = _cover_image_file(children)
        if cover_file is not None:
            try:
                drive.download_file(cover_file["id"], thumb)
                if os.path.getsize(thumb) > 0:
                    return thumb, "cover"
            except Exception:  # noqa: BLE001 - gradient fallback
                pass
    cover.write_gradient_png(thumb, theme or "default", seed)
    return thumb, "gradient"


def _ordered(wavs, marker):
    if not wavs:
        return []
    names = (marker or {}).get("tracks")
    if names:
        by_name = {c["name"]: c for c in wavs}
        out = [by_name[n] for n in names if n in by_name]
        # append any WAVs the marker missed, in created order
        seen = {c["name"] for c in out}
        out += [c for c in wavs if c["name"] not in seen]
        return out
    return sorted(wavs, key=lambda c: c.get("createdTime", ""))


def _track_title(file_name):
    import os
    return os.path.splitext(file_name)[0]


def _oslo_today():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Europe/Oslo")).date().isoformat()


def _oslo_now():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Europe/Oslo"))


def _parse_iso(value):
    from datetime import datetime
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _same_instant(a, b):
    """True when two ISO timestamps are the same instant. YouTube returns
    Zulu time (2026-12-18T11:00:00Z); slots are Europe/Oslo isoformat
    (2026-12-18T12:00:00+01:00) — a string prefix compare fails on these
    and wrongly failed the post-upload verify (07.12 duplicate uploads)."""
    from datetime import timezone
    da = _parse_iso(a.replace("Z", "+00:00")) if a else None
    db = _parse_iso(b.replace("Z", "+00:00")) if b else None
    if da is None or db is None:
        return False
    if da.tzinfo is None:
        da = da.replace(tzinfo=timezone.utc)
    if db.tzinfo is None:
        db = db.replace(tzinfo=timezone.utc)
    return da == db


def _read_schedule(drive, anthems_id):
    sched, fid = _read_or_create(drive, anthems_id, SCHEDULE_FILE, None)
    return (sched or {"entries": []}), fid


def _read_schedule_live(drive, anthems_id):
    """SCHEDULE.json synced against YouTube itself (Sigurd, 02.12.2026:
    the channel is the source of truth for taken 12:00 Oslo slots, not
    the local file). Entries whose video no longer exists on the channel
    (deleted in Studio) are dropped and the file is rewritten. Returns
    (sched, fid, yt_error_or_None); on any YouTube failure the local
    schedule is returned unchanged so the run degrades gracefully."""
    sched, fid = _read_schedule(drive, anthems_id)
    try:
        from worker.integrations import youtube_client
        if not youtube_client.credentials_available():
            return sched, fid, "no youtube creds"
        up = youtube_client.YouTubeUploader()
        vids = up.list_scheduled_videos()
        live_ids = {v.get("video_id") for v in vids}
        base = "https://www.googleapis.com/youtube/v3"
        kept, dropped = [], []
        for e in (sched.get("entries") or []):
            vid = e.get("youtube_video_id")
            if not vid or vid in live_ids:
                kept.append(e)
                continue
            # 13.12.2026 fix (To-Do entry 34, bug 2): the uploads-playlist
            # route can miss live private-scheduled videos (videos.list
            # visibility/scope mismatch), which wrongly culled their
            # SCHEDULE.json entries (Netherlands ftbQTh9UGwA dropped
            # twice on 13.12). Verify each id directly with videos.list:
            # KEEP the entry when the video exists; drop only when the
            # API definitively returns no such video.
            try:
                chk = up._full_call("GET", base + "/videos",
                                    params={"part": "status", "id": vid})
                if chk.get("items"):
                    kept.append(e)
                else:
                    dropped.append(e)
            except Exception:
                kept.append(e)  # on any API error, keep (graceful degrade)
        if dropped:
            sched["entries"] = kept
            _write_json(drive, anthems_id, SCHEDULE_FILE, sched, fid)
        return sched, fid, None
    except Exception as exc:
        return sched, fid, str(exc)


def _scheduled_future_count(sched, now=None):
    """Entries publishing inside the live buffer window (now .. now +
    SCHEDULE_TARGET_DAYS). Far-future target-dated entries (Bastille
    Day) do not consume the daily buffer."""
    now = now or _oslo_now()
    horizon = now + timedelta(days=SCHEDULE_TARGET_DAYS)
    n = 0
    for e in (sched.get("entries") or []):
        pub = _parse_iso(e.get("publish_at"))
        if pub is not None and now < pub <= horizon:
            n += 1
    return n


def _next_publish_slot(sched, now=None):
    """First free Oslo day at SCHEDULE_PUBLISH_HOUR, starting today."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    now = now or _oslo_now()
    taken = set()
    for e in (sched.get("entries") or []):
        pub = _parse_iso(e.get("publish_at"))
        if pub is not None:
            taken.add(pub.date())
    day = now.date()
    for _ in range(120):
        if day not in taken:
            slot = datetime(day.year, day.month, day.day,
                            SCHEDULE_PUBLISH_HOUR, 0, 0,
                            tzinfo=ZoneInfo("Europe/Oslo"))
            if slot > now:
                return slot.isoformat()
        day = day + timedelta(days=1)
    return None


def _slot_on_or_after(sched, date_str):
    """First free Oslo 12:00 slot on/after date_str. Used for
    target-dated queue items (e.g. the Bastille Day collection), which
    publish on their target date instead of the next daily slot."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    try:
        day = datetime.fromisoformat(date_str).date()
    except (TypeError, ValueError):
        return None
    taken = set()
    for e in (sched.get("entries") or []):
        pub = _parse_iso(e.get("publish_at"))
        if pub is not None:
            taken.add(pub.date())
    for _ in range(400):
        if day not in taken:
            slot = datetime(day.year, day.month, day.day,
                            SCHEDULE_PUBLISH_HOUR, 0, 0,
                            tzinfo=ZoneInfo("Europe/Oslo"))
            return slot.isoformat()
        day = day + timedelta(days=1)
    return None


def _ext_for_mime(mime):
    return {
        "audio/ogg": ".ogg",
        "audio/mpeg": ".mp3",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/flac": ".flac",
        "audio/x-flac": ".flac",
        "audio/webm": ".weba",
        "audio/mp4": ".m4a",
    }.get((mime or "").lower(), ".ogg")


def _synthetic_clips(workdir, count=2, seconds=5):
    """Local lavfi clips: exercise the footage path with no API."""
    import os
    from worker.rendering import footage as footage_mod

    raws = []
    for i in range(count):
        src = os.path.join(workdir, "synthetic_%d.mp4" % i)
        footage_mod._run([
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=24",
            "-t", str(seconds), "-an",
            "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p", src,
        ])
        raws.append(src)
    return raws


def _footage_provider():
    """Pick the stock-footage client: Pexels first, Pixabay fallback.

    Returns (client_module, provider_name) or (None, None) when no
    footage credential is bound to the deployment.
    """
    from worker.integrations import pexels_client
    from worker.integrations import pixabay_client

    if pexels_client.credentials_available():
        return pexels_client, "Pexels"
    if pixabay_client.credentials_available():
        return pixabay_client, "Pixabay"
    return None, None


FOOTAGE_MISSING_REASON = (
    "footage required: neither PEXELS_API_KEY nor PIXABAY_API_KEY "
    "bound to deployment"
)

# Unverified-channel upload cap (Sigurd, 01.12): the EE Music account is
# not phone-verified yet, so YouTube rejects uploads longer than 15
# minutes ("Video too long"). SHORT videos publish daily as before;
# LONG videos are still rendered and archived to Drive but their
# YouTube upload is paused until the channel is verified at
# https://www.youtube.com/verify. Remove or raise this constant after
# verification; the scan's retry path then uploads parked videos from
# their Drive MP4s automatically.
MAX_YT_UPLOAD_SECONDS = 840.0


def _read_or_create(drive, folder_id, name, default):
    children = drive.list_children(folder_id)
    f = _by_name(children, name)
    if f is None:
        return default, None
    return drive.read_json(f["id"]), f["id"]


def _write_json(drive, folder_id, name, obj, file_id=None):
    if file_id:
        drive.update_json(file_id, obj)
        return file_id
    children = drive.list_children(folder_id)
    f = _by_name(children, name)
    if f:
        drive.update_json(f["id"], obj)
        return f["id"]
    return drive.upload_json(folder_id, name, obj)["id"]


def _queue_write(drive, folder_id, queue, queue_fid, updates=(), deletes=()):
    """12.12.2026 clobber fix (Sigurd chat: «fix it so it works as I want»).

    ANTHEM_QUEUE.json is one Drive file shared by concurrent runs and
    chat-side edits. Writing the whole in-memory copy wipes every edit
    made after this run first read the queue (12.12 evidence: the scan's
    19:43Z Brazil write erased the review=ok verdicts for
    Slovakia/Kenya/Bulgaria written ~18:25Z). So EVERY queue write now
    re-reads the queue FRESH from Drive immediately before writing,
    applies ONLY this item's narrow mutations, and writes that.
    updates = [(section, key, value)]; deletes = [(section, key)].
    """
    fresh, fresh_fid = _read_or_create(drive, folder_id,
                                       ANTHEM_QUEUE_FILE, {})
    if not isinstance(fresh, dict) or not fresh:
        fresh, fresh_fid = queue, queue_fid
    for section, key, value in updates or ():
        base = fresh.get(section)
        if not isinstance(base, dict):
            base = {}
            fresh[section] = base
        base[key] = value
    for section, key in deletes or ():
        base = fresh.get(section)
        if isinstance(base, dict):
            base.pop(key, None)
    return _write_json(drive, folder_id, ANTHEM_QUEUE_FILE, fresh,
                       fresh_fid or queue_fid)


def _ensure_child_folder(drive, parent_id, name):
    children = drive.list_children(parent_id)
    existing = _by_name(children, name)
    if existing and existing.get("mimeType") == "application/vnd.google-apps.folder":
        return existing["id"]
    return drive.create_folder(parent_id, name)["id"]


def _apply_catalog_overrides(entries):
    """Merge curated overrides into a catalog entry list (see
    ANTHEM_CATALOG_OVERRIDES). Never replaces Wikidata entries for
    countries that do have one — only fills the gaps."""
    have = {e.get("country") for e in entries}
    merged = list(entries)
    for country, entry in ANTHEM_CATALOG_OVERRIDES.items():
        if country not in have:
            merged.append(dict(entry))
    return sorted(merged, key=lambda e: e.get("country") or "")


def _load_anthem_catalog(drive, anthems_id):
    import time

    cat, fid = _read_or_create(drive, anthems_id, ANTHEM_CATALOG_FILE, None)
    if cat and cat.get("entries"):
        age = time.time() - float(cat.get("fetched_epoch") or 0)
        if age < ANTHEM_CATALOG_MAX_AGE_SECONDS:
            return _apply_catalog_overrides(cat["entries"])
    from worker.integrations import wikidata_client

    entries = wikidata_client.fetch_anthem_catalog()
    if not entries:
        if cat and cat.get("entries"):
            return _apply_catalog_overrides(cat["entries"])  # stale catalog beats no catalog
        raise RuntimeError("empty anthem catalog from Wikidata")
    entries = _apply_catalog_overrides(entries)
    _write_json(drive, anthems_id, ANTHEM_CATALOG_FILE,
                {"fetched_epoch": time.time(), "entries": entries}, fid)
    return entries


# Sigurd, 05.12.2026 (chat): queue items in PAIRED_AFTER are ordered
# immediately after their partner key, so a pair renders back-to-back in
# the same scan and both videos publish at the SAME slot.
PAIRED_AFTER = {"song: Daloy Politsey (In Ale Gasn)": "Russia"}


def _anthem_queue_order(anthems, songs):
    """Queue order (Sigurd, 02.12.2026): ALL national anthems first,
    GDP largest first (see worker/integrations/gdp_order.py); famous
    songs only after every anthem. The 01.12 one-song-per-three-anthems
    interleave is retired — Battle Hymn scheduled before remaining
    anthems was wrong. Countries without GDP data go to the tail,
    alphabetical."""
    from worker.integrations import gdp_order

    rank = {name.lower(): i for i, name in enumerate(gdp_order.GDP_ORDER)}

    def sort_key(item):
        r = rank.get(item["key"].lower())
        if r is not None:
            return (0, r, "")
        return (1, 0, item["key"].lower())

    order = sorted(anthems, key=sort_key)
    order.extend(songs)
    # Sigurd, 05.12.2026 (chat): PAIRED_AFTER moves a paired item right
    # after its partner (two videos going up at the same time).
    for _key, _partner in PAIRED_AFTER.items():
        _item = next((i for i in order if i["key"] == _key), None)
        if _item is None:
            continue
        order.remove(_item)
        _pos = next((i for i, x in enumerate(order) if x["key"] == _partner),
                    None)
        if _pos is None:
            order.append(_item)
        else:
            order.insert(_pos + 1, _item)
    return order


def _queue_items(catalog):
    """Build (anthems, songs) queue items from the anthem catalog.

    Anthems pick up ANTHEM_TARGET_DATES (empty since 05.12 — France is a normal anthem country; Bastille target lives on the song entries);
    songs are FAMOUS_SONGS + FRENCH_PATRIOTIC_SONGS, the latter with
    target_date set.
    """
    anthems = [
        {"kind": "anthem", "key": c["country"], "title": c["anthem"],
         "country": c["country"], "audio_file": c["audio_file"],
         "target_date": ANTHEM_TARGET_DATES.get(c["country"])}
        for c in catalog
    ]
    songs = [
        {"kind": "song", "key": "song: " + s["key"], "title": s["key"],
         "country": s["country"], "subtitle": s["subtitle"],
         "audio_file": s.get("audio_file"), "target_date": s.get("target_date"),
         "audio_override": s.get("audio_override")}
        for s in list(FAMOUS_SONGS) + list(FAMOUS_SONGS_EXTRA) \
            + list(FRENCH_PATRIOTIC_SONGS)
    ]
    return anthems, songs


def _item_not_before(item):
    """ISO date from which a queue item may render: target_date minus
    the schedule buffer, so target-dated items (Bastille Day) only
    enter the queue when their publish window opens. None = always
    eligible."""
    td = item.get("target_date")
    if not td:
        return None
    from datetime import date, timedelta
    try:
        d = date.fromisoformat(td) - timedelta(days=SCHEDULE_TARGET_DAYS)
    except ValueError:
        return None
    return d.isoformat()


def _item_eligible(item, today=None):
    today = today or _oslo_today()
    nb = _item_not_before(item)
    return not nb or nb <= today


def _qc_max_failures():
    """AI QC renders after which a queue item is blocked (Sigurd,
    02.12.2026). Env AI_QC_MAX_FAILURES, default 3."""
    import os
    try:
        return max(1, int(os.environ.get("AI_QC_MAX_FAILURES", "3")))
    except ValueError:
        return 3


def _qc_failure_count(queue, key):
    try:
        entry = (queue.get("qc_failures") or {}).get(key) or {}
        return int(entry.get("count") or 0)
    except (TypeError, ValueError):
        return 0


def _qc_blocked(queue, key):
    return _qc_failure_count(queue, key) >= _qc_max_failures()


def _qc_issues_summary(attempts):
    """One-line human-readable summary of AI QC attempts (for logs)."""
    parts = []
    for a in attempts:
        v = a.get("vision") or {}
        au = a.get("audio") or {}
        bits = list(v.get("issues") or []) + list(au.get("issues") or [])
        if not bits:
            bits = [v.get("summary") or au.get("summary") or ""]
        parts.append("vision=%s audio=%s: %s" % (
            v.get("verdict") or v.get("error") or "?",
            au.get("verdict") or au.get("error") or "?",
            "; ".join(b for b in bits if b)[:200]))
    return " | ".join(parts)[:600]


def _build_metadata(album_name, theme, marker, chap_data, total_seconds, clips=None, provider=None):
    from worker.rendering import chapters as chap
    hours = total_seconds / 3600.0
    theme_label = THEME_LABELS.get(theme, "Chill")
    length_txt = ("%d hours" % round(hours)) if hours >= 2 else ("1 hour+" if hours >= 1 else "%d minutes" % max(1, round(total_seconds / 60.0)))
    title = "%s | Full Album | %s Study Music (%s)" % (album_name, theme_label, length_txt)

    lines = [
        "Welcome to %s — a %s full album of original %s study music." % (album_name, length_txt.lower(), theme_label),
        "",
        "All music on this channel is original AI-composed instrumentals, generated by our own engine. No samples, no third-party licenses.",
        "",
        (_footage_source_line("", clips=clips, provider=provider) if clips else "Video footage: real-world clips via Pexels/Pixabay (free licenses)."),
        "",
        "Tracklist / chapters:",
    ]
    lines += chap.chapter_lines(chap_data["chapters"])
    lines += [
        "",
        "Listen while studying, reading, writing or working. Subscribe for new albums.",
    ]
    description = "\n".join(lines)

    tags = list(GENERIC_TAGS)
    tags += [theme, theme_label.lower(), "lofi", album_name.lower()]
    yt_over = (marker or {}).get("youtube") or {}
    return {
        "title": yt_over.get("title", title),
        "description": yt_over.get("description", description),
        "tags": yt_over.get("tags", tags),
    }


ANTHEM_FACTS = {
    "United States": "The lyrics were written by Francis Scott Key in 1814 after the British bombardment of Fort McHenry in the Battle of Baltimore (War of 1812), set to the tune of the British song \"To Anacreon in Heaven\". Made the official national anthem in 1931.",
    "China": "Written in 1934 with lyrics by Tian Han and music by Nie Er for the film \"Sons and Daughters in a Time of Storm\"; de facto anthem from 1949, officially adopted in 1978 and enshrined in the 2004 constitution. Nie Er died in 1935, so the work is public domain in China.",
    "Germany": "Lyrics by Hoffmann von Fallersleben (1841, Heligoland); the melody is Joseph Haydn's 1797 imperial hymn \"Gott erhalte Franz den Kaiser\". Adopted as the anthem in 1922; since 1952 only the third stanza (\"Einigkeit und Recht und Freiheit\") is official.",
    "Japan": "The 31-syllable lyrics are a waka poem of the Heian period (anthologized in the Kokin Wakashu, 905); the melody was composed in 1880 by Yoshiisa Oe and Akitsune Oe. Formally established as the national anthem by law in 1999.",
    "India": "Written and composed by Rabindranath Tagore in 1911 (\"Bharoto Bhagyo Bidhata\"), first sung at the Calcutta session of the Indian National Congress and adopted as India's national anthem in 1950. Tagore also wrote Bangladesh's anthem \"Amar Shonar Bangla\".",
    "France": "Written and composed by Rouget de Lisle in Strasbourg in 1792 during the Revolutionary Wars; adopted in 1795, again in 1879, and as the official anthem in the 1946 constitution. This video uses the full 1907 Pathe phono-cinema film with singer Jean Note (public domain).",
    "Russia": "The current melody was composed by Alexander Alexandrov in 1939; the lyrics by Sergey Mikhalkov date from 2000 (first version 1944). Adopted as the anthem of the Russian Federation in 2000.",
    "Italy": "Written by Goffredo Mameli in 1847 and set to music by Michele Novaro; adopted as the provisional anthem of unified Italy in 1861 and as the official anthem of the Republic in 1946.",
    "United Kingdom": "\"God Save the King\" has no official lyrics; the words are sung to various traditional melodies. It has been the British anthem since the 18th century and is also used by several Commonwealth realms.",
}


def _footage_source_line(country, clips=None, provider=None, recipe=None):
    """Sigurd 02.12.2026 (BINDING): name the ACTUAL footage sources — provider,
    license, site and clip IDs — never a generic Pexels/Pixabay line."""
    if recipe and recipe.get("footage"):
        return "Video footage: %s" % recipe["footage"]
    if clips:
        prov = provider or "Pixabay"
        key = prov.lower()
        site = {"pixabay": "pixabay.com", "pexels": "pexels.com"}.get(key, key + ".com")
        lic = {"pixabay": "Pixabay Content License", "pexels": "Pexels license"}.get(key, prov + " license")
        ids = ", ".join("%s (%s)" % (c.get("id"), c.get("user") or "?") for c in clips)
        return ("Video footage: %d %s stock clips under the free %s (%s) — clip IDs: %s."
                % (len(clips), prov, lic, site, ids))
    return "Video footage: real-world clips of %s via Pexels/Pixabay (free licenses)." % country


def _anthem_metadata(target, audio_info, wikipedia_url=None, clips=None, footage_provider=None, recipe=None):
    artist = audio_info.get("artist") or "unknown artist"
    lic = audio_info.get("license") or "free license"
    audio_file = target.get("audio_file") or audio_info.get("file") or ""
    if audio_file:
        music_credit = "Music: %s — %s, from Wikimedia Commons (%s)." % (artist, lic, audio_file)
    else:
        music_credit = "Music: %s — %s (source: Wikimedia Commons)." % (artist, lic)
    country = target["country"]
    facts = ANTHEM_FACTS.get(country) or ANTHEM_FACTS.get(target.get("key")) or ""
    if target.get("kind") == "song":
        title = "%s | %s" % (target["title"], target["subtitle"])
        intro = "%s — the famous %s of %s. %s" % (target["title"], target["subtitle"], country, facts)
        tags = [
            target["title"].lower(), country.lower(),
            "patriotic song", "folk song", "hymn",
            "instrumental", "anthem",
        ]
    else:
        title = "National Anthem of %s | %s" % (country, target["title"])
        intro = "The national anthem of %s: %s. %s" % (country, target["title"], facts)
        tags = [
            "national anthem", country.lower(), target["title"].lower(),
            "anthem", "hymn", "instrumental", "flag",
            "%s national anthem" % country.lower(),
        ]
    if recipe and recipe.get("title"):
        title = str(recipe["title"])
    intro = " ".join(intro.split())
    wiki = wikipedia_url or (
        "https://en.wikipedia.org/wiki/" + target["title"].replace(" ", "_"))
    lines = [
        intro,
        "",
        "Wikipedia: %s" % wiki,
        "",
        music_credit,
        _footage_source_line(country, clips, footage_provider, recipe),
        "",
    ]
    if recipe and recipe.get("extra_description"):
        lines += [str(x) for x in recipe["extra_description"]] + [""]
    lines.append("Video by Etesiai Echo. Subscribe for national anthems and original music.")
    description = "\n".join(lines)
    while len(description.encode("utf-8")) > 4900 and clips:
        clips = clips[:-1]
        lines[5] = _footage_source_line(country, clips, footage_provider, recipe)
        description = "\n".join(lines)
    return {"title": title, "description": description, "tags": tags}


def _render_one(album_folder_id, test_seconds, drive, uploader=None,
                progress=None):
    """Full pipeline for one album folder. Returns the render log dict."""
    import os
    import tempfile
    from worker.integrations import drive_client
    from worker.integrations import youtube_client
    from worker.rendering import chapters as chap
    from worker.rendering import footage as footage_mod
    from worker.rendering import video

    children = drive.list_children(album_folder_id)
    marker_file = _by_name(children, drive_client.RENDER_MARKER)
    if not marker_file:
        # markerless explicit render: treat the folder itself as the order
        marker = {}
    else:
        marker = drive.read_json(marker_file["id"])
    if marker and marker.get("status") not in (None, "ready", "complete"):
        return {"skipped": True, "reason": "marker status=%s" % marker.get("status"),
                "folder_id": album_folder_id}

    album_name = marker.get("album") or album_folder_id
    theme = marker.get("theme", "default")
    wavs = _ordered(_wavs(children), marker)
    if not wavs:
        return {"skipped": True, "reason": "no wav masters in folder",
                "folder_id": album_folder_id}

    # footage + Drive writer availability checked BEFORE the (large) WAV
    # download: both are binding requirements for a publishable render
    if not test_seconds:
        if _footage_provider()[0] is None:
            return {
                "skipped": True,
                "reason": FOOTAGE_MISSING_REASON,
                "folder_id": album_folder_id,
            }
        if not drive_client.write_credentials_available():
            return {
                "skipped": True,
                "reason": "Drive OAuth writer required: drive_refresh_token "
                          "not bound (service accounts cannot own files)",
                "folder_id": album_folder_id,
            }

    workdir = tempfile.mkdtemp(prefix="album-")
    wav_paths = []
    tracks = []
    for i, w in enumerate(wavs, 1):
        dest = os.path.join(workdir, "track_%03d.wav" % i)
        drive.download_file(w["id"], dest, size_hint=w.get("size"))
        wav_paths.append(dest)
        tracks.append((_track_title(w["name"]), chap.wav_duration_seconds(dest)))
        if progress:
            progress({"stage": "download_wavs", "done": i, "total": len(wavs)})

    chap_data = chap.build_chapters(tracks)

    # ---- BINDING: footage only, never still images -------------------
    clips_meta = []
    footage_provider = None
    if test_seconds:
        raws = _synthetic_clips(workdir)
        reel = footage_mod.build_reel(
            raws, os.path.join(workdir, "reel.mp4"))
        out_path = os.path.join(workdir, "album.mp4")
        footage_mod.render_footage_video(
            reel, wav_paths, out_path,
            duration=chap_data["total_seconds"],
            test_seconds=test_seconds,
        )
        visual = "footage (synthetic test)"
    else:
        try:
            provider, footage_provider = _footage_provider()
            queries = THEME_FOOTAGE_QUERIES.get(theme) or THEME_FOOTAGE_QUERIES["default"]
            target = min(float(chap_data["total_seconds"]), 900.0)
            if progress:
                progress({"stage": "collect_footage",
                          "target_seconds": round(target, 1)})
            clips = footage_mod.collect_clips(
                provider, queries, os.path.join(workdir, "raw"), target)
            if progress:
                progress({"stage": "build_reel", "clips": len(clips)})
            reel = footage_mod.build_reel(
                [c["path"] for c in clips], os.path.join(workdir, "reel.mp4"))
            out_path = os.path.join(workdir, "album.mp4")
            footage_mod.render_footage_video(
                reel, wav_paths, out_path,
                duration=chap_data["total_seconds"],
                progress=(lambda info: progress(
                    dict(info, stage="render"))
                ) if progress else None,
            )
            visual = "footage"
            clips_meta = [
                {"id": c["id"], "user": c["user"], "duration": c["duration"]}
                for c in clips
            ]
        except Exception as exc:  # noqa: BLE001 - skip, never still-fallback
            return {
                "skipped": True,
                "reason": "footage pipeline failed: %s" % exc,
                "folder_id": album_folder_id,
            }

    rendered_seconds = video.probe_duration_seconds(out_path)
    size = os.path.getsize(out_path)

    meta = _build_metadata(album_name, theme, marker, chap_data, chap_data["total_seconds"], clips=clips_meta, provider=footage_provider)

    log = {
        "album": album_name,
        "theme": theme,
        "folder_id": album_folder_id,
        "visual": visual,
        "footage_provider": footage_provider,
        "footage_clips": clips_meta,
        "tracks": [
            {"title": t, "time": c["time"], "seconds": c["seconds"]}
            for t, c in zip([x[0] for x in tracks], chap_data["chapters"])
        ],
        "audio_total_seconds": chap_data["total_seconds"],
        "rendered_seconds": rendered_seconds,
        "mp4_bytes": size,
        "youtube": meta,
        "test": bool(test_seconds),
    }

    if test_seconds:
        log["skipped_uploads"] = "test mode"
        return log

    writer = drive_client.DriveWriter()

    # 1) Drive archive — always first, quota-independent deliverable
    if progress:
        progress({"stage": "upload_drive"})
    up = writer.upload_resumable(
        album_folder_id,
        "%s (Full Album).mp4" % album_name,
        out_path,
        "video/mp4",
    )
    log["drive_file_id"] = up["id"]
    log["drive_file_name"] = up.get("name")
    log["youtube_uploaded"] = False

    # 2) YouTube — best effort; retried by scan on later runs
    if uploader is not None and rendered_seconds > MAX_YT_UPLOAD_SECONDS:
        # paused (Sigurd, 01.12): too long for the unverified channel
        if progress:
            progress({"stage": "upload_paused_too_long",
                      "seconds": round(rendered_seconds)})
        log["youtube_error"] = (
            "paused: video too long for unverified channel "
            "(%.0fs > %.0fs cap); archives to Drive, uploads after "
            "verification" % (rendered_seconds, MAX_YT_UPLOAD_SECONDS)
        )
    elif uploader is not None:
        try:
            if progress:
                progress({"stage": "upload_youtube"})
            res = uploader.upload_video(
                out_path, meta["title"], meta["description"], meta["tags"]
            )
            log["youtube_uploaded"] = True
            log["youtube_video_id"] = res.get("id")
            # custom thumbnail (Sigurd, 01.12.2026): the album's own
            # cover image, else the theme gradient — best effort
            try:
                thumb, source = _write_thumbnail(
                    workdir, album_name, theme, children, drive)
                uploader.set_thumbnail(res.get("id"), thumb)
                log["youtube_thumbnail"] = source
            except Exception as exc:  # noqa: BLE001 - logged, not fatal
                log["youtube_thumbnail_error"] = (
                    youtube_client.describe_thumbnail_error(exc))
        except Exception as exc:  # noqa: BLE001 - recorded, never fatal here
            log["youtube_uploaded"] = False
            log["youtube_error"] = youtube_client.describe_error(exc)
    else:
        log["youtube_error"] = "no YouTube credentials bound to deployment"

    log_file = writer.upload_json(
        album_folder_id, drive_client.RENDER_LOG, log
    )
    log["render_log_id"] = log_file["id"]
    return log


def _anthem_impl(root_folder_id, country, test_seconds, progress=None,
                 publish_at=None, skip_keys=None):
    """Render one national anthem video. Returns the render log dict.

    publish_at (ISO, Oslo) uploads the video as private with publishAt
    set — YouTube publishes it automatically (scheduled buffer mode).
    """
    import os
    import tempfile
    from datetime import timedelta
    from worker.integrations import commons_client
    from worker.integrations import drive_client
    from worker.integrations import youtube_client
    from worker.rendering import footage as footage_mod
    from worker.rendering.video import probe_duration_seconds

    if not test_seconds and not drive_client.write_credentials_available():
        return {"skipped": True,
                "reason": "Drive OAuth writer required: drive_refresh_token "
                          "not bound (service accounts cannot own files)"}
    drive = drive_client.DriveWriter()
    anthems_id = _ensure_child_folder(drive, root_folder_id, ANTHEM_FOLDER_NAME)

    queue, queue_fid = _read_or_create(
        drive, anthems_id, ANTHEM_QUEUE_FILE, {})
    done = queue.get("done", {})

    # 08.12.2026 dedupe fix (8x Indonesia duplicate uploads): a key that
    # already has an entry with a youtube_video_id in SCHEDULE.json is
    # never re-rendered or re-uploaded, even if a previous done-marking
    # failed (e.g. after a yt-verify quota error).
    try:
        _sched0, _sfid0 = _read_schedule(drive, anthems_id)
        _scheduled_keys = {e.get("key") for e in (_sched0.get("entries") or [])
                           if e.get("youtube_video_id")}
    except Exception:
        _scheduled_keys = set()

    catalog = _load_anthem_catalog(drive, anthems_id)
    anthems, songs = _queue_items(catalog)
    target = None
    if country:
        q = country.strip().lower()
        target = next((a for a in anthems if a["key"].lower() == q), None)
        if target is None:
            target = next((s for s in songs if s["title"].lower() == q), None)
        if target is None:
            return {"skipped": True,
                    "reason": "country not in anthem catalog: %s" % country}
    else:
        # GDP order (largest economy first), songs after all anthems;
        # see _anthem_queue_order. Target-dated items (Bastille Day)
        # are skipped until their window opens; see _item_not_before.
        order = _anthem_queue_order(anthems, songs)
        skip = set(skip_keys or [])
        for item in order:
            if (item["key"] in done or item["key"] in skip
                    or item["key"] in _scheduled_keys):
                continue
            if (queue.get("pending_review") or {}).get(item["key"]):
                continue  # rendered, held for visual review (12.12 BINDING)
            if _qc_blocked(queue, item["key"]):
                continue  # AI QC rejected this item repeatedly; blocked
            if not _item_eligible(item):
                continue
            target = item
            break
        if target is None:
            return {"skipped": True, "reason": "all queue items rendered"}

    if target["key"] in _scheduled_keys:
        return {"skipped": True,
                "reason": "key '%s' already has a YouTube entry in SCHEDULE.json - not re-rendered/re-uploaded (dedupe fix 08.12.2026)" % target["key"],
                "key": target["key"]}
    country_name = target["country"]

    # Sigurd, 02.12.2026 - AI-PREPARED RECIPES: when the automation's AI
    # run has written a recipe for this queue item into ANTHEM_RECIPES.json
    # (chosen Commons audio, vision-verified clips with exact cut points),
    # the worker executes that recipe exactly instead of searching footage
    # itself. The AI does the content choices; the worker is mechanical.
    recipe = None
    try:
        recipes, _rfid = _read_or_create(
            drive, anthems_id, ANTHEM_RECIPES_FILE, {})
        pool = recipes.get("recipes") if isinstance(
            recipes.get("recipes"), dict) else recipes
        recipe = (pool or {}).get(target["key"])
        if recipe and recipe.get("audio_file"):
            target["audio_file"] = recipe["audio_file"]
    except Exception:
        recipe = None

    # Sigurd, 12.12.2026 (BINDING, chat): screen the recipe clips BEFORE any
    # render work. Wrong-country footage must never render again. A recipe
    # with <10 clean clips fails the item into qc_failures (no retry loop).
    if recipe and recipe.get("clips") and not test_seconds:
        _bl_ids = set()
        try:
            _bl, _bl_fid = _read_or_create(
                drive, anthems_id, "RENDER_CLIPS.json", {})

            def _collect_ids(o, acc):
                if isinstance(o, list):
                    for x in o:
                        _collect_ids(x, acc)
                elif isinstance(o, dict):
                    for k, v in o.items():
                        if k == "id" and isinstance(v, (int, str)):
                            acc.add(v)
                        else:
                            _collect_ids(v, acc)
            _collect_ids(_bl, _bl_ids)
        except Exception:
            pass
        screen = _screen_recipe_clips(
            country_name, recipe["clips"], _bl_ids,
            footage_fallback=bool(recipe.get("footage_fallback")))
        if not screen["ok"]:
            fails = queue.setdefault("qc_failures", {})
            fails[target["key"]] = {
                "count": _qc_failure_count(queue, target["key"]) + 1,
                "last": _oslo_now().isoformat(),
                "reason": "clip screen: %d/%d clean - %s" % (
                    screen["clean"], screen["n_clips"],
                    "; ".join(screen["faults"][:6])),
            }
            _queue_write(drive, anthems_id, queue, queue_fid,
                         updates=[("qc_failures", target["key"],
                                   fails[target["key"]])])
            return {"skipped": True,
                    "reason": "recipe clip screen FAILED: %d/%d clean clips "
                              "(need >= %d) - %s" % (
                                  screen["clean"], screen["n_clips"],
                                  CLIP_SCREEN_MIN_CLEAN,
                                  "; ".join(screen["faults"][:6])),
                    "country": country_name, "key": target["key"],
                    "clip_screen": screen}

    # Sigurd, 05.12.2026 (chat): recipe "audio_files" = SEVERAL audio
    # tracks played AT THE SAME TIME (mixed in the audio stage below).
    recipe_audio_files = []
    if recipe and isinstance(recipe.get("audio_files"), list):
        recipe_audio_files = [a for a in recipe["audio_files"]
                              if isinstance(a, (str, dict))]

    # Target-dated items (Bastille Day collection) publish on their
    # target date, not on the next daily slot.
    if target.get("target_date") and publish_at:
        sched_now, _sfid, _yterr = _read_schedule_live(drive, anthems_id)
        slot = _slot_on_or_after(sched_now, target["target_date"])
        if slot:
            publish_at = slot

    # Sigurd, 05.12.2026 (chat): recipe "same_slot_as" = publish THIS
    # video at the SAME publishAt slot as the given queue key (two
    # videos going up at the same time - e.g. Russia anthem + Daloy
    # Politsey). Partner slot read from the live-synced SCHEDULE.json;
    # the LAST matching entry wins (fresh renders append at the end).
    if recipe and recipe.get("same_slot_as") and publish_at:
        sched_p, _sfid2, _yterr2 = _read_schedule_live(drive, anthems_id)
        _other = str(recipe["same_slot_as"])
        _slot = None
        for _e in (sched_p.get("entries") or []):
            if _e.get("key") == _other and _e.get("publish_at"):
                _slot = _e["publish_at"]
        if _slot:
            publish_at = _slot

    # ---- per-country custom footage (Sigurd, 01.12): a file named
    # "<country> - footage.<ext>" in the Anthems folder overrides the
    # stock-footage search for that country (e.g. "France - footage.webm",
    # the 1907 PD phono-cinéthéâtre La Marseillaise film).
    override_clip = None
    try:
        prefix = (country_name + " - footage.").lower()
        for f in drive.list_children(anthems_id):
            low = (f.get("name") or "").lower()
            if low.startswith(prefix) and not low.endswith(".json"):
                override_clip = f
                break
    except Exception:
        override_clip = None

    # Sigurd, 03.12.2026 (BINDING): NO RECIPE, NO VIDEO. The worker never
    # self-selects footage. Without an AI-written recipe for this exact
    # queue key in ANTHEM_RECIPES.json the worker STOPS here (skipped,
    # nothing rendered, nothing uploaded). The only allowed footage
    # sources are the recipe's own 'clips' list or a Drive footage
    # override file ("<Country> - footage.*") referenced by the recipe.
    # The automation run (Vibe) must write the recipe first.
    if not test_seconds and (
            not recipe
            or (not recipe.get("clips") and override_clip is None)):
        return {"skipped": True,
                "reason": "no recipe for key '%s' in ANTHEM_RECIPES.json (or recipe without clips/Drive footage override) - worker stopped (Sigurd 03.12.2026)" % target["key"],
                "country": country_name,
                "key": target["key"]}

    provider, footage_provider = _footage_provider()
    if (not test_seconds and provider is None and override_clip is None
            and not (recipe and recipe.get("clips"))):
        return {"skipped": True,
                "reason": FOOTAGE_MISSING_REASON,
                "country": country_name}

    workdir = tempfile.mkdtemp(prefix="anthem-")
    # Audio override (02.12): a Drive file "<Country> - audio.<ext>" in the
    # Anthems folder replaces the Commons fetch (Wikimedia 429 workaround).
    override_audio = None
    try:
        wanted = (target.get("audio_override") or "").strip().lower()
        aprefix = (country_name + " - audio.").lower()
        children = [f for f in drive.list_children(anthems_id)
                    if not (f.get("name") or "").lower().endswith(".json")]
        # exact per-song override name wins over the country prefix
        if wanted:
            override_audio = next(
                (f for f in children
                 if (f.get("name") or "").lower() == wanted), None)
        if override_audio is None:
            override_audio = next(
                (f for f in children
                 if (f.get("name") or "").lower().startswith(aprefix)), None)
    except Exception:
        override_audio = None
    if (not test_seconds and len(recipe_audio_files) >= 2
            and override_audio is None):
        # Sigurd, 05.12.2026 (chat, BINDING e.g. for Russia): mix ALL
        # listed tracks into one (ffmpeg amix, duration=longest) so they
        # play at the same time. Entries: "File:..." (Commons, free
        # license by construction) or {"drive": "<name prefix>"} matched
        # against files in the Anthems folder.
        import subprocess as _sp
        mix_paths = []
        mix_credits = []
        for entry in recipe_audio_files:
            if isinstance(entry, dict) and entry.get("drive"):
                dpref = str(entry["drive"]).lower()
                df = next((c for c in drive.list_children(anthems_id)
                           if (c.get("name") or "").lower().startswith(dpref)),
                          None)
                if df is None:
                    return {"skipped": True,
                            "reason": "recipe audio_files: no file starting "
                                      "with '%s' in Anthems" % dpref,
                            "country": country_name, "key": target["key"]}
                p = os.path.join(workdir, "mix_%02d%s" % (
                    len(mix_paths), os.path.splitext(df["name"])[1]))
                drive.download_file(df["id"], p, size_hint=df.get("size"))
                mix_paths.append(p)
                mix_credits.append("%s (Drive file in Anthems)" % df["name"])
            else:
                fname = entry if isinstance(entry, str) else str(
                    entry.get("commons") or entry.get("file") or "")
                ainfo = commons_client.get_audio_info(fname)
                p = os.path.join(workdir, "mix_%02d%s" % (
                    len(mix_paths), _ext_for_mime(ainfo.get("mime"))))
                commons_client.download(ainfo["url"], p)
                mix_paths.append(p)
                mix_credits.append("%s — %s (%s)" % (
                    fname, ainfo.get("artist") or "unknown",
                    ainfo.get("license") or "unknown license"))
        mixed = os.path.join(workdir, "anthem_audio_mixed.m4a")
        cmd = ["ffmpeg", "-y"]
        for p in mix_paths:
            cmd += ["-i", p]
        cmd += ["-filter_complex",
                "amix=inputs=%d:duration=longest:dropout_transition=0"
                % len(mix_paths),
                "-c:a", "aac", "-b:a", "192k", mixed]
        proc = _sp.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            return {"skipped": True,
                    "reason": "audio mix failed: %s" % proc.stderr[-300:],
                    "country": country_name, "key": target["key"]}
        audio_dest = mixed
        audio_source = "mixed %d tracks (recipe audio_files)" % len(mix_paths)
        audio_info = {"artist": "; ".join(mix_credits),
                      "license": "per-track credits in the render log",
                      "mime": "audio/aac", "url": None,
                      "duration_seconds": None}
    elif override_audio is not None and not test_seconds:
        audio_info = {
            "artist": "archived PD recording (see render log)",
            "license": "Public domain",
            "mime": "audio/aac",
            "url": None,
            "duration_seconds": None,
        }
        audio_dest = os.path.join(
            workdir, "anthem_audio" + os.path.splitext(override_audio["name"])[1])
        drive.download_file(override_audio["id"], audio_dest,
                            size_hint=override_audio.get("size"))
        audio_source = "drive override (%s)" % override_audio.get("name")
    else:
        try:
            audio_info = commons_client.get_audio_info(target["audio_file"])
            audio_dest = os.path.join(
                workdir, "anthem_audio%s" % _ext_for_mime(audio_info.get("mime")))
            commons_client.download(audio_info["url"], audio_dest)
            audio_source = "commons"
        except Exception as exc:  # noqa: BLE001 - skip, keep the queue moving
            return {"skipped": True,
                    "reason": "audio fetch failed: %s" % exc,
                    "country": country_name,
                    "key": target["key"]}

    audio_seconds = probe_duration_seconds(audio_dest) \
        or audio_info.get("duration_seconds") or 0
    if audio_seconds < 20:
        return {"skipped": True,
                "reason": "anthem audio too short (%.0fs)" % audio_seconds,
                "country": country_name,
                "key": target["key"]}

    # Sigurd, 02.12 QC: "listen" to the downloaded clip — reject silent
    # or near-silent audio (bad tune source) before spending a render.
    from worker.rendering.video import audio_qc
    qc = audio_qc(audio_dest)
    if not qc["ok"]:
        return {"skipped": True,
                "reason": "audio QC failed: %s" % qc["reason"],
                "country": country_name,
                "key": target["key"]}

    # Sigurd, 02.12.2026 — AI QUALITY CONTROL (binding): a multimodal
    # model WATCHES the reel frames and LISTENS to the audio before
    # anything may publish. On a "fail" verdict the attempt is discarded
    # and retried with a different clip mix (up to AI_QC_MAX_ATTEMPTS
    # attempts); after AI_QC_MAX_FAILURES failed renders the item is
    # blocked in ANTHEM_QUEUE.json ("qc_failures"). Without
    # MISTRAL_API_KEY the gate is skipped (logged) and only the
    # deterministic ffmpeg QC above applies.
    import math
    from worker.rendering import ai_qc as ai_qc_mod
    ai_qc_ctx = {
        "title": target["title"],
        "country": country_name,
        "kind": target.get("kind") or "anthem",
        "subtitle": target.get("subtitle") or "",
        "audio_file": target.get("audio_file") or "",
    }
    try:
        max_attempts = 1 if (test_seconds or recipe) else max(
            1, int(os.environ.get("AI_QC_MAX_ATTEMPTS", "2")))
    except ValueError:
        max_attempts = 2
    qc_attempts = []
    reel = None
    clips = []
    segments = None
    beat_sync = False
    footage_provider = None
    out_path = os.path.join(workdir, "anthem.mp4")
    try:
        for attempt in range(1, max_attempts + 1):
            reel_path = os.path.join(
                workdir, "reel.mp4" if attempt == 1 else "reel%d.mp4" % attempt)
            if recipe and recipe.get("clips") and not test_seconds:
                # execute the AI-prepared recipe exactly: download each
                # chosen clip, cut [start, start+duration], concat in order
                if progress:
                    progress({"stage": "recipe_footage",
                              "country": country_name})
                import requests as _requests
                _UA = {"User-Agent": "EE-Music-video-pipeline/1.1 "
                                     "(managed workflow)"}
                if len(recipe["clips"]) < 10:
                    raise RuntimeError(
                        "recipe: %d clips < 10 — Sigurd 05.12 (BINDING): "
                        "a video must have at least 10 clips"
                        % len(recipe["clips"]))
                _scenic = [i for i, rc in enumerate(recipe["clips"])
                           if rc.get("scenic_end")]
                if any(i < len(recipe["clips"]) - 1 for i in _scenic):
                    raise RuntimeError(
                        "recipe: scenic_end only allowed on the LAST clip "
                        "(Sigurd 05.12: longer scenic footage at the very end)")
                paths = []
                for i, rc in enumerate(recipe["clips"]):
                    try:
                        raw = os.path.join(workdir, "rc_%03d.mp4" % i)
                        if rc.get("file"):
                            # Sigurd 05.12: Commons also has videos — a
                            # clip may name a Commons file
                            # ("file": "File:..."), resolved and downloaded
                            # via the Commons client (pipeline UA +
                            # throttling retries).
                            cinfo = commons_client.get_audio_info(
                                str(rc["file"]))
                            commons_client.download(cinfo["url"], raw)
                        else:
                            r = _requests.get(str(rc.get("url") or ""),
                                              timeout=180, stream=True,
                                              headers=_UA)
                            r.raise_for_status()
                            with open(raw, "wb") as fh:
                                for chunk in r.iter_content(1024 * 1024):
                                    fh.write(chunk)
                        qc2 = footage_mod.qc_clip(raw)
                        if not qc2.get("ok"):
                            continue
                        # Sigurd, 05.12.2026 (BINDING): footage must be
                        # HORIZONTAL and fill the whole screen - portrait
                        # clips (height > width) are rejected outright.
                        if (qc2.get("height") or 0) > (qc2.get("width") or 0):
                            continue
                        # Sigurd 05.12 (BINDING): every clip 5-10 s, ~5 s —
                        # EXCEPT the last clip when marked scenic_end:
                        # a longer scenic cut plays at the very end
                        du = float(rc.get("duration") or 5.0)
                        if rc.get("scenic_end"):
                            du = max(5.0, du)
                        else:
                            du = min(10.0, max(5.0, du))
                        start = float(rc.get("start") or 0.0)
                        cut = os.path.join(workdir, "cut_%03d.mp4" % i)
                        footage_mod.normalize_clip(
                            raw, cut, max_seconds=du, start=start)
                        paths.append(cut)
                        clips.append({
                            "path": cut, "id": rc.get("id") or rc.get("file"),
                            "user": rc.get("user") or "",
                            "duration": du, "start": start, "qc": qc2})
                    except Exception:
                        continue
                if not paths:
                    raise RuntimeError("recipe: all clips failed download/cut")
                if len(paths) < 10:
                    raise RuntimeError(
                        "recipe: only %d usable clips (portrait/failed clips "
                        "dropped) - Sigurd 05.12 (BINDING): >=10 clips, all "
                        "horizontal, filling the screen" % len(paths))
                reel = footage_mod.build_reel(paths, reel_path)
                footage_provider = "recipe (%d AI-chosen clips)" % len(paths)
                segments, beat_sync = None, False
            elif override_clip is not None and not test_seconds:
                # custom footage: download, split into normalized chunks
                if attempt > 1:
                    break  # custom footage has no random mix to retry
                if progress:
                    progress({"stage": "custom_footage",
                              "country": country_name})
                src = os.path.join(workdir, "override_src")
                drive.download_file(override_clip["id"], src,
                                   size_hint=override_clip.get("size"))
                chunk_paths = footage_mod.split_clip(
                    src, os.path.join(workdir, "cut"))
                if progress:
                    progress({"stage": "build_reel",
                              "clips": len(chunk_paths)})
                reel = footage_mod.build_reel(chunk_paths, reel_path)
                footage_provider = "custom (%s)" % (
                    override_clip.get("name") or "file")
                clips = [{
                    "path": None,
                    "id": override_clip.get("name") or "custom footage",
                    "duration": probe_duration_seconds(src),
                    "user": "custom footage (see render log)",
                }]
            else:
                queries = [
                    "%s landscape" % country_name,
                    "%s nature" % country_name,
                    "%s aerial" % country_name,
                    "%s city" % country_name,
                    "%s 4k" % country_name,
                    "%s flag" % country_name,
                ] + COUNTRY_EXTRA_QUERIES.get(
                    country_name.strip().lower(), [])
                if progress:
                    progress({"stage": "collect_footage",
                              "country": country_name, "attempt": attempt})
                # Sigurd, 02.12: clip tags must confirm the target country —
                # fuzzy search alone put wrong-country clips in anthems.
                # min_clips: the reel changes clip ~every 10 s, so a long
                # anthem needs many clips, not a few long ones.
                # Sigurd 05.12 (BINDING): min 10 clips per video
                min_clips = min(40, max(
                    10, int(math.ceil(float(audio_seconds) / 10.0))))
                clips = footage_mod.collect_clips(
                    provider, queries,
                    os.path.join(workdir,
                                 "raw" if attempt == 1 else "raw%d" % attempt),
                    max(float(audio_seconds), 60.0),
                    require_tags=_country_footage_tokens(country_name),
                    min_clips=min_clips,
                    seed=attempt)
                if progress:
                    progress({"stage": "build_reel", "clips": len(clips),
                              "attempt": attempt})
                # Sigurd, 02.12: cut the reel ~every 10 s, snapped to the
                # music's beats when possible (fixed 10 s cuts, then plain
                # build_reel, on any error).
                try:
                    segments, beat_sync = footage_mod.beat_segments(
                        audio_dest, total=float(audio_seconds))
                    reel = footage_mod.build_reel_timed(
                        [c["path"] for c in clips], reel_path, segments,
                        seed=attempt * 7919)
                except Exception:
                    segments, beat_sync = None, False
                    reel = footage_mod.build_reel(
                        [c["path"] for c in clips], reel_path)
            # AI QC gate: the model watches + listens (skipped in test mode)
            if not test_seconds and ai_qc_mod.credentials_available():
                if progress:
                    progress({"stage": "ai_qc", "attempt": attempt,
                              "country": country_name})
                verdict = ai_qc_mod.qc_render(
                    reel, audio_dest, ai_qc_ctx, workdir)
                qc_attempts.append(verdict)
                if not verdict.get("ok"):
                    continue  # rejected: discard attempt, retry new footage
            break
        if qc_attempts and not qc_attempts[-1].get("ok"):
            # every attempt was rejected by the AI QC: count the failure
            # and (after AI_QC_MAX_FAILURES) block the item in the queue
            fails = queue.setdefault("qc_failures", {})
            n = _qc_failure_count(queue, target["key"]) + 1
            fails[target["key"]] = {
                "count": n,
                "last": _oslo_now().isoformat(),
                "attempts": qc_attempts[-3:],
            }
            _queue_write(drive, anthems_id, queue, queue_fid,
                         updates=[("qc_failures", target["key"],
                                   fails[target["key"]])])
            return {
                "skipped": True,
                "reason": "AI QC rejected all %d attempt(s): %s" % (
                    len(qc_attempts), _qc_issues_summary(qc_attempts)),
                "country": country_name,
                "key": target["key"],
                "ai_qc": qc_attempts,
                "qc_blocked": _qc_blocked(queue, target["key"]),
            }
        footage_mod.render_footage_video(
            reel, [audio_dest], out_path,
            duration=audio_seconds,
            test_seconds=test_seconds or None,
            progress=(lambda info: progress(
                dict(info, stage="render"))
            ) if progress else None,
        )
    except Exception as exc:  # noqa: BLE001 - skip, never still-fallback
        return {"skipped": True,
                "reason": "footage pipeline failed: %s" % exc,
                "country": country_name,
                "key": target["key"]}

    # Sigurd, 02.12.2026: the run checks its OWN render before anything
    # is uploaded or marked done. Failure = skipped, stays undone.
    from worker.rendering.video import verify_render
    _ver = verify_render(out_path, expected_duration=(None if test_seconds else audio_seconds))
    if not _ver["ok"]:
        return {"skipped": True,
                "reason": "self-check failed: %s" % "; ".join(_ver["reasons"]),
                "country": country_name, "key": target["key"],
                "self_check": _ver}

    meta = _anthem_metadata(
        target, audio_info, wikipedia_url=(recipe or {}).get("wikipedia"),
        clips=clips, footage_provider=footage_provider, recipe=recipe)
    log = {
        "type": target["kind"],
        "key": target["key"],
        "self_check": _ver,
        "recipe": bool(recipe),
        "title": target["title"],
        "country": country_name,
        "audio_file": target["audio_file"],
  "audio_source": audio_source,
        "audio_artist": audio_info.get("artist"),
        "audio_license": audio_info.get("license"),
        "audio_seconds": audio_seconds,
        "audio_qc": qc,
        "ai_qc": qc_attempts or None,
        "cut_segments": len(segments) if segments else None,
        "cut_avg_seconds": (round(float(audio_seconds) / len(segments), 1)
                            if segments else None),
        "beat_sync": beat_sync,
        "target_date": target.get("target_date"),
        "visual": "footage",
        "footage_provider": footage_provider,
        "footage_clips": [
            {"id": c["id"], "user": c["user"], "duration": c["duration"],
             "qc": c.get("qc")}
            for c in clips
        ],
        "rendered_seconds": probe_duration_seconds(out_path),
        "mp4_bytes": os.path.getsize(out_path),
        "youtube": meta,
        "test": bool(test_seconds),
    }

    if test_seconds:
        log["skipped_uploads"] = "test mode"
        return log

    if target["kind"] == "song":
        mp4_name = "%s - %s.mp4" % (target["title"], country_name)
    else:
        mp4_name = "National Anthem of %s.mp4" % country_name
    if progress:
        progress({"stage": "upload_drive", "country": country_name})
    # 08.12.2026 fix: reuse an existing identical mp4 instead of piling up
    # duplicate copies in the Anthems folder (13x Indonesia copies happened).
    _mp4_size = str(os.path.getsize(out_path))
    _existing = None
    try:
        _existing = next((f for f in drive.list_children(anthems_id)
                          if (f.get("name") or "") == mp4_name
                          and str(f.get("size") or "") == _mp4_size), None)
    except Exception:
        _existing = None
    if _existing is not None:
        up = {"id": _existing["id"], "name": mp4_name, "reused": True}
        log["drive_file_reused"] = True
    else:
        up = drive.upload_resumable(anthems_id, mp4_name, out_path, "video/mp4")
    log["drive_file_id"] = up["id"]
    log["drive_file_name"] = up.get("name")
    log["youtube_uploaded"] = False

    # Sigurd, 12.12.2026 (BINDING, chat): NO video is uploaded to YouTube
    # without a REAL visual review. The 02.12 "hold removed" shortcut let
    # 50+ defective videos reach the channel. The hold is REINSTATED and
    # is not optional: after the render, 12 evenly spaced frames are
    # dumped to Drive (ANTHEM_QC - <title> - NN.jpg), the key is written
    # to pending_review + done, and this worker STOPS. The 2-hourly
    # automation run (Vibe, native vision, NO paid API) reviews the frames;
    # only review[key]="ok" lets review_upload publish it. A rejected key
    # goes to qc_failures and is dropped.
    if not test_seconds:
        try:
            _nframes = _dump_qc_frames(
                drive, anthems_id, out_path, target["title"],
                float(log.get("rendered_seconds") or 0), workdir, n=12)
        except Exception as exc:  # noqa: BLE001 - hold is mandatory
            return {"skipped": True,
                    "reason": "QC frame dump failed - video HELD, not "
                              "uploaded: %s" % exc,
                    "country": country_name, "key": target["key"]}
        log["held_for_review"] = True
        log["qc_frame_count"] = _nframes
        log_file = drive.upload_json(
            anthems_id, ANTHEM_LOG_PREFIX + target["title"] + ".json", log)
        log["render_log_id"] = log_file["id"]
        queue.setdefault("pending_review", {})[target["key"]] = {
            "drive_file_id": log.get("drive_file_id"),
            "render_log_id": log_file["id"],
            "title": target["title"],
            "country": country_name,
            "qc_frames": _nframes,
            "held": _oslo_now().isoformat(),
        }
        queue.setdefault("done", {})[target["key"]] = _oslo_today()
        _queue_write(drive, anthems_id, queue, queue_fid,
                     updates=[("pending_review", target["key"],
                               queue["pending_review"][target["key"]]),
                              ("done", target["key"], _oslo_today())])
        return log

    if youtube_client.credentials_available():
        if float(audio_seconds or 0) > MAX_YT_UPLOAD_SECONDS:
            # paused (Sigurd, 01.12): too long for the unverified channel
            log["youtube_error"] = (
                "paused: video too long for unverified channel "
                "(%.0fs > %.0fs cap)" % (audio_seconds, MAX_YT_UPLOAD_SECONDS)
            )
        else:
            try:
                if progress:
                    progress({"stage": "upload_youtube",
                              "country": country_name})
                uploader = youtube_client.YouTubeUploader()
                res = uploader.upload_video(
                    out_path, meta["title"], meta["description"], meta["tags"],
                    publish_at=publish_at)
                log["youtube_uploaded"] = True
                log["youtube_video_id"] = res.get("id")
                # Sigurd, 02.12: confirm on YouTube itself that the video
                # exists with the right privacy/publishAt before done.
                try:
                    _live = {v.get("video_id"): v
                             for v in uploader.list_scheduled_videos()}
                    _v = _live.get(res.get("id"))
                    log["yt_verified"] = bool(_v)
                    if _v:
                        log["yt_privacy"] = _v.get("privacy_status")
                        log["yt_publish_at"] = _v.get("publish_at")
                    if _v is None or (publish_at and _v and
                                      not _same_instant(str(_v.get("publish_at") or ""), publish_at)):
                        log["youtube_error"] = "yt verify: video not found or publishAt mismatch"
                except Exception as exc:
                    log["yt_verified"] = False
                    log["yt_verify_error"] = str(exc)
                # per-country playlist (Sigurd, 01.12.2026): find or create
                # the playlist named after the country, add the video
                try:
                    playlist_id = uploader.ensure_playlist(country_name)
                    uploader.add_to_playlist(playlist_id, res.get("id"))
                    log["youtube_playlist_id"] = playlist_id
                except Exception as exc:  # noqa: BLE001 - best effort, logged
                    log["youtube_playlist_error"] = (
                        youtube_client.describe_playlist_error(exc))
                # custom thumbnail (Sigurd, 01.12.2026): deterministic
                # per-country gradient — best effort
                try:
                    thumb, source = _write_thumbnail(
                        workdir, country_name, "default")
                    uploader.set_thumbnail(res.get("id"), thumb)
                    log["youtube_thumbnail"] = source
                except Exception as exc:  # noqa: BLE001 - logged, not fatal
                    log["youtube_thumbnail_error"] = (
                        youtube_client.describe_thumbnail_error(exc))
            except Exception as exc:  # noqa: BLE001 - recorded, retried manually
                log["youtube_error"] = youtube_client.describe_error(exc)
    else:
        log["youtube_error"] = "no YouTube credentials bound to deployment"

    log_file = drive.upload_json(
        anthems_id, ANTHEM_LOG_PREFIX + target["title"] + ".json", log)
    log["render_log_id"] = log_file["id"]

    # scheduled upload (buffer mode): record the slot
    if log.get("youtube_uploaded") and publish_at:
        log["scheduled_publish_at"] = publish_at
        sched, sched_fid = _read_schedule(drive, anthems_id)
        entries = sched.get("entries") or []
        entries.append({
            "key": target["key"],
            "title": meta["title"],
            "youtube_video_id": log["youtube_video_id"],
            "publish_at": publish_at,
        })
        cutoff = _oslo_now() - timedelta(days=14)
        sched["entries"] = [
            e for e in entries
            if (_parse_iso(e.get("publish_at")) or _oslo_now()) > cutoff
        ]
        _write_json(drive, anthems_id, SCHEDULE_FILE, sched, sched_fid)

    # upload failure (quota or anything else): leave the item undone
    # so the next run re-renders and retries the upload (01.12: the
    # Germany anthem was about to be marked done despite a failed
    # YouTube upload, which would have silently dropped it)
    # 08.12.2026 fix: a SUCCESSFUL upload is marked done even when the
    # post-upload live verify failed (quotaExceeded etc.) - otherwise every
    # scan re-uploaded the same anthem (8x Indonesia duplicates).
    err = "" if log.get("youtube_uploaded") else str(log.get("youtube_error") or "")
    if err:
        log["queue_note"] = ("not marked done: upload failed — "
                             "next run retries (%s)" % err[:140])
        return log

    queue["done"] = done
    queue["done"][target["key"]] = _oslo_today()
    _queue_write(drive, anthems_id, queue, queue_fid,
                 updates=[("done", target["key"], _oslo_today())])
    return log


def _selftest_impl():
    import os
    import tempfile
    from worker.integrations import drive_client
    from worker.integrations import pexels_client
    from worker.integrations import pixabay_client
    from worker.integrations import youtube_client
    from worker.rendering import chapters as chap
    from worker.rendering import cover
    from worker.rendering import footage as footage_mod
    from worker.rendering import video

    workdir = tempfile.mkdtemp(prefix="selftest-")
    wav = video.make_test_wav(os.path.join(workdir, "tone.wav"), seconds=30)
    cover_png = cover.write_gradient_png(
        os.path.join(workdir, "cover.png"), "lofi", "Selftest"
    )
    tracks = [("Selftest Tone", chap.wav_duration_seconds(wav))]
    chap_data = chap.build_chapters(tracks)

    # footage pipeline: synthetic lavfi clips -> reel -> 10s render
    raws = _synthetic_clips(workdir)
    reel = footage_mod.build_reel(raws, os.path.join(workdir, "reel.mp4"))
    out = os.path.join(workdir, "selftest_footage.mp4")
    footage_mod.render_footage_video(
        reel, [wav], out, duration=10, test_seconds=10)
    duration = video.probe_duration_seconds(out)

    # AI QC (Sigurd, 02.12): report key presence; when bound, run one
    # live vision call on sampled reel frames to prove the gate works.
    from worker.rendering import ai_qc as ai_qc_mod
    ai_qc_report = {"credentials": ai_qc_mod.credentials_available()}
    if ai_qc_report["credentials"]:
        try:
            frames = ai_qc_mod.extract_frames(
                reel, os.path.join(workdir, "qc_frames"), count=4)
            ai_qc_report["live_vision_qc"] = ai_qc_mod.vision_qc(
                frames, {"title": "Selftest Tone",
                         "country": "Testland",
                         "kind": "selftest",
                         "subtitle": "synthetic lavfi clips",
                         "audio_file": "tone.wav"})
        except Exception as exc:  # noqa: BLE001 - selftest stays green
            ai_qc_report["live_vision_qc"] = {"error": str(exc)[:200]}

    # Sigurd, 12.12.2026 (BINDING): selftest PROVES the deterministic clip
    # screen works - it must reject wrong-country/render clips and pass
    # clean ones, or the selftest fails loudly.
    _bad = _screen_recipe_clips("Morocco", [
        {"id": 18386, "user": "stockfootage",
         "note": "eiffel tower paris france at night"},
        {"id": 3713, "user": "cruise",
         "note": "hong kong cruise ship harbour aerial"},
        {"id": 9999, "user": "blenderking",
         "note": "flag waving loop"},
    ], {1510})
    _good = _screen_recipe_clips("Morocco", [
        {"id": 100 + i, "user": "filmmaker%d" % i,
         "note": "casablanca hassan ii mosque morocco"}
        for i in range(12)], set())
    # 12.12.2026 (BINDING): duplicate-clip rules are proven too - exact
    # (id,start) repeats, >2 uses of one id and adjacent same-id segments
    # hard-fail a recipe; the "footage_fallback" flag lifts the rule-17
    # limits (but never the rule-16 exact-repeat ban).
    _dupe = _screen_recipe_clips("Morocco", [
        {"id": 100 + i, "user": "filmmaker%d" % i,
         "note": "casablanca hassan ii mosque morocco"}
        for i in range(12)] + [
        {"id": 102, "start": 5, "user": "filmmaker2",
         "note": "casablanca hassan ii mosque morocco"},
        {"id": 102, "start": 5, "user": "filmmaker2",
         "note": "casablanca hassan ii mosque morocco"},
        {"id": 100, "start": 0, "user": "filmmaker0",
         "note": "casablanca hassan ii mosque morocco"},
        {"id": 100, "start": 10, "user": "filmmaker0",
         "note": "casablanca hassan ii mosque morocco"},
        {"id": 100, "start": 20, "user": "filmmaker0",
         "note": "casablanca hassan ii mosque morocco"}], set())
    _fb_clips = ([{"id": 100, "start": s, "user": "fb%d" % s,
                   "note": "casablanca hassan ii mosque morocco"}
                  for s in (0, 10, 20)] +
                 [{"id": 200 + i, "start": 0, "user": "fbu%d" % i,
                   "note": "casablanca hassan ii mosque morocco"}
                  for i in range(9)])
    _fb_no = _screen_recipe_clips("Morocco", _fb_clips, set())
    _fb_yes = _screen_recipe_clips("Morocco", _fb_clips, set(),
                                   footage_fallback=True)
    clip_screen_selftest = {
        "rejects_bad_recipe": (not _bad["ok"]) and len(_bad["faults"]) == 3,
        "passes_clean_recipe": _good["ok"] and _good["clean"] == 12,
        "rejects_duplicate_clips": (
            (not _dupe["ok"])
            and any("rule 16" in f for f in _dupe["faults"])
            and any("rule 17" in f for f in _dupe["faults"])),
        "fallback_allows_rule17_reuse": (
            (not _fb_no["ok"]) and _fb_yes["ok"]),
    }
    if not all(clip_screen_selftest.values()):
        raise RuntimeError(
            "clip screen selftest FAILED: %s" % clip_screen_selftest)

    return {
        "ffmpeg": "ok",
        "clip_screen": clip_screen_selftest,
        "footage": "ok",
        "mp4_bytes": os.path.getsize(out),
        "mp4_duration_seconds": duration,
        "chapters": chap_data["chapters"],
        "cover_bytes": os.path.getsize(cover_png),
        "drive_credentials": bool(os.environ.get("GDRIVE_SA_JSON", "").strip()),
        "drive_write_credentials": drive_client.write_credentials_available(),
        "youtube_credentials": youtube_client.credentials_available(),
        "pexels_credentials": pexels_client.credentials_available(),
        "pixabay_credentials": pixabay_client.credentials_available(),
        "ai_qc": ai_qc_report,
    }


def _scan_impl(root_folder_id):
    from worker.integrations import drive_client
    from worker.integrations import youtube_client
    drive = drive_client.DriveClient()
    uploader = youtube_client.YouTubeUploader() if youtube_client.credentials_available() else None
    to_render = []
    to_upload = []

    def walk(folder_id, folder_name, depth):
        if depth > 3:
            return
        children = drive.list_children(folder_id)
        marker = _by_name(children, drive_client.RENDER_MARKER)
        log_file = _by_name(children, drive_client.RENDER_LOG)
        mp4s = _mp4s(children)
        if marker and not log_file and not mp4s:
            to_render.append({"folder_id": folder_id, "folder_name": folder_name})
        elif log_file and mp4s and uploader is not None:
            info = drive.read_json(log_file["id"])
            if not info.get("youtube_uploaded"):
                dur = float(info.get("rendered_seconds") or 0)
                if dur > MAX_YT_UPLOAD_SECONDS:
                    pass  # parked: too long until the channel is verified
                else:
                    mp4 = mp4s[0]
                    to_upload.append({
                    "folder_id": folder_id,
                    "folder_name": folder_name,
                    "mp4_file_id": mp4["id"],
                    "render_log_id": log_file["id"],
                    "meta": info.get("youtube", {}),
                    "album": info.get("album", folder_name),
                })
        for c in children:
            if c.get("mimeType") == "application/vnd.google-apps.folder":
                walk(c["id"], c["name"], depth + 1)

    walk(root_folder_id, "root", 0)
    return {"to_render": to_render, "to_upload": to_upload,
            "youtube_credentials": uploader is not None}


def _yt_retry_impl(job):
    import os
    import tempfile
    from worker.integrations import drive_client
    from worker.integrations import youtube_client
    drive = drive_client.DriveClient()
    uploader = youtube_client.YouTubeUploader()
    workdir = tempfile.mkdtemp(prefix="yt-retry-")
    mp4_path = os.path.join(workdir, "album.mp4")
    drive.download_file(job["mp4_file_id"], mp4_path)
    meta = job.get("meta") or {}
    res = uploader.upload_video(
        mp4_path, meta.get("title", job["album"]),
        meta.get("description", ""), meta.get("tags", []),
    )
    info = drive.read_json(job["render_log_id"])
    info["youtube_uploaded"] = True
    info["youtube_video_id"] = res.get("id")
    # custom thumbnail (Sigurd, 01.12.2026): album cover from the
    # folder if present, else the gradient — best effort, logged
    thumbnail = None
    try:
        try:
            children = drive.list_children(job["folder_id"])
        except Exception:  # noqa: BLE001 - folder may be gone; gradient
            children = None
        thumb, thumbnail = _write_thumbnail(
            workdir, job.get("album", "Album"),
            (info.get("theme") or "default"), children, drive)
        uploader.set_thumbnail(res.get("id"), thumb)
        info["youtube_thumbnail"] = thumbnail
    except Exception as exc:  # noqa: BLE001 - upload already succeeded
        info["youtube_thumbnail_error"] = (
            youtube_client.describe_thumbnail_error(exc))
    drive.update_json(job["render_log_id"], info)
    return {"folder_id": job["folder_id"], "album": job["album"],
            "youtube_video_id": res.get("id")}


# ---------------------------------------------------------------- activities

@activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=2)
async def selftest_activity() -> dict:
    return await asyncio.to_thread(_selftest_impl)


@activity(start_to_close_timeout=timedelta(minutes=30), retry_policy_max_attempts=2)
async def scan_activity(root_folder_id: str) -> dict:
    return await asyncio.to_thread(_scan_impl, root_folder_id)


SCAN_LOCK_FILE = "SCAN_LOCK.json"
SCAN_LOCK_TTL = timedelta(minutes=150)


@activity(start_to_close_timeout=timedelta(minutes=5), retry_policy_max_attempts=1)
async def scan_lock_activity(root_folder_id: str) -> dict:
    """07.12.2026: single-render lock. acquired=False when another scan
    holds a fresh lock; stale locks expire after SCAN_LOCK_TTL."""
    import datetime as _dt
    from worker.integrations import drive_client
    drive = drive_client.DriveWriter()
    anthems_id = _ensure_child_folder(drive, root_folder_id, ANTHEM_FOLDER_NAME)
    lock, fid = _read_or_create(drive, anthems_id, SCAN_LOCK_FILE, {})
    now = _dt.datetime.now(_dt.timezone.utc)
    held = lock.get("held_at")
    if held:
        try:
            t = _dt.datetime.fromisoformat(str(held).replace("Z", "+00:00"))
            if now - t < SCAN_LOCK_TTL:
                return {"acquired": False, "held_at": held}
        except Exception:
            pass
    lock = {"held_at": now.isoformat(), "pid": os.getpid()}
    _write_json(drive, anthems_id, SCAN_LOCK_FILE, lock, fid)
    return {"acquired": True, "held_at": lock["held_at"]}


@activity(start_to_close_timeout=timedelta(minutes=5), retry_policy_max_attempts=1)
async def scan_unlock_activity(root_folder_id: str) -> dict:
    from worker.integrations import drive_client
    drive = drive_client.DriveWriter()
    anthems_id = _ensure_child_folder(drive, root_folder_id, ANTHEM_FOLDER_NAME)
    lock, fid = _read_or_create(drive, anthems_id, SCAN_LOCK_FILE, {})
    lock["held_at"] = None
    _write_json(drive, anthems_id, SCAN_LOCK_FILE, lock, fid)
    return {"released": True}


@activity(start_to_close_timeout=timedelta(hours=4), retry_policy_max_attempts=2)
async def render_album_activity(album_folder_id: str, test_seconds: int = 0) -> dict:
    def impl():
        from worker.integrations import drive_client
        from worker.integrations import youtube_client
        drive = drive_client.DriveClient()
        uploader = None
        if not test_seconds and youtube_client.credentials_available():
            uploader = youtube_client.YouTubeUploader()
        return _render_one(album_folder_id, test_seconds, drive, uploader,
                           progress=_hb)
    return await asyncio.to_thread(impl)


@activity(start_to_close_timeout=timedelta(hours=2), retry_policy_max_attempts=2)
async def youtube_retry_activity(job: dict) -> dict:
    return await asyncio.to_thread(_yt_retry_impl, job)


@activity(start_to_close_timeout=timedelta(hours=3), retry_policy_max_attempts=2)
async def anthem_activity(root_folder_id: str, country: str = "", test_seconds: int = 0, publish_at: str = "", skip_keys: Optional[list] = None) -> dict:
    return await asyncio.to_thread(_anthem_impl, root_folder_id, country,
                                   test_seconds, progress=_hb,
                                   publish_at=publish_at or None,
                                   skip_keys=skip_keys or None)


def _buffer_status_impl(root_folder_id):
    """Count the live scheduled buffer and compute the next free slot."""
    from worker.integrations import drive_client
    drive = drive_client.DriveWriter()
    anthems_id = _ensure_child_folder(drive, root_folder_id, ANTHEM_FOLDER_NAME)
    sched, _fid, _yterr = _read_schedule_live(drive, anthems_id)
    n = _scheduled_future_count(sched)
    return {
        "scheduled_future": n,
        "missing": max(0, SCHEDULE_TARGET_DAYS - n),
        "next_slot": _next_publish_slot(sched),
        "target_days": SCHEDULE_TARGET_DAYS,
    }


@activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=2)
async def buffer_status_activity(root_folder_id: str) -> dict:
    return await asyncio.to_thread(_buffer_status_impl, root_folder_id)


def _reschedule_impl(root_folder_id):
    """Sigurd, 07.12.2026: apply each scheduled entry's target_publish_at
    to the live YouTube video (videos.update part=status), then re-sync
    SCHEDULE.json (publish_at := live). YouTube stays source of truth.
    """
    from datetime import timezone
    from worker.integrations import drive_client
    from worker.integrations import youtube_client
    drive = drive_client.DriveWriter()
    anthems_id = _ensure_child_folder(drive, root_folder_id, ANTHEM_FOLDER_NAME)
    sched, fid = _read_schedule(drive, anthems_id)
    if not youtube_client.credentials_available():
        return {"error": "no youtube creds"}
    up = youtube_client.YouTubeUploader()
    live = {v.get("video_id"): v for v in up.list_scheduled_videos()}
    changes = []
    for e in sched.get("entries") or []:
        vid = e.get("youtube_video_id")
        if not vid or e.get("status") != "scheduled":
            continue
        target = e.get("target_publish_at") or e.get("publish_at")
        if not target:
            continue
        dt = _parse_iso(target)
        if dt is None:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        target_z = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        live_pa = (live.get(vid) or {}).get("publish_at")
        if live_pa == target_z:
            changes.append({"key": e.get("key"), "video_id": vid,
                            "publish_at": target_z, "result": "already_ok"})
            continue
        try:
            up.set_publish_at(vid, target_z)
            changes.append({"key": e.get("key"), "video_id": vid,
                            "from": live_pa, "to": target_z, "result": "updated"})
            e["publish_at"] = target_z
        except Exception as exc:
            changes.append({"key": e.get("key"), "video_id": vid,
                            "from": live_pa, "to": target_z,
                            "result": "error", "error": str(exc)[:300]})
    _write_json(drive, anthems_id, SCHEDULE_FILE, sched, fid)
    verify = [{"video_id": v.get("video_id"),
               "publish_at": v.get("publish_at"),
               "privacy_status": v.get("privacy_status")}
              for v in up.list_scheduled_videos()]
    return {"changes": changes, "verify": verify}


@activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=2)
async def reschedule_activity(root_folder_id: str) -> dict:
    return await asyncio.to_thread(_reschedule_impl, root_folder_id)



@activity(start_to_close_timeout=timedelta(minutes=30), retry_policy_max_attempts=2)
async def review_upload_activity(root_folder_id: str) -> dict:
    return await asyncio.to_thread(_review_upload_impl, root_folder_id)


def _anthem_queue_pending_impl(root_folder_id):
    """Count anthem/song queue items not yet rendered."""
    from worker.integrations import drive_client
    drive = drive_client.DriveWriter()
    anthems_id = _ensure_child_folder(drive, root_folder_id, ANTHEM_FOLDER_NAME)
    queue, _fid = _read_or_create(drive, anthems_id, ANTHEM_QUEUE_FILE, {})
    done = set((queue.get("done") or {}).keys())
    pending = set((queue.get("pending_review") or {}).keys())
    catalog = _load_anthem_catalog(drive, anthems_id)
    anthems, songs = _queue_items(catalog)
    order = _anthem_queue_order(anthems, songs)
    # only items eligible today count (target-dated ones wait for
    # their window, e.g. Bastille Day, and must not defer albums);
    # keys held for visual review count as filled (12.12 BINDING) so
    # the buffer never over-renders while reviews are pending.
    return sum(1 for item in order
               if item["key"] not in done and item["key"] not in pending
               and _item_eligible(item)
               and not _qc_blocked(queue, item["key"]))


@activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=2)
async def anthem_queue_pending_activity(root_folder_id: str) -> int:
    return await asyncio.to_thread(_anthem_queue_pending_impl, root_folder_id)


def _dump_qc_frames(drive, anthems_id, mp4_path, title, duration, workdir, n=12):
    """Sigurd, 02.12.2026: dump evenly spaced frames of the finished
    render to Drive so the 2-hourly automation run (Vibe, native vision,
    NO paid API) can review the actual video before it is published."""
    import os
    import subprocess
    from worker.rendering.video import probe_duration_seconds
    dur = duration or probe_duration_seconds(mp4_path)
    step = max(1, int(float(dur) / max(1, n)))
    frames_dir = os.path.join(workdir, "qc_frames")
    os.makedirs(frames_dir, exist_ok=True)
    pat = os.path.join(frames_dir, "f_%03d.jpg")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", mp4_path,
         "-vf", "select='not(mod(n\\,%d))',scale=640:-2" % step,
         "-vsync", "vfr", "-q:v", "4", pat],
        capture_output=True, text=True, check=True)
    count = 0
    for fn in sorted(os.listdir(frames_dir)):
        if not fn.endswith(".jpg"):
            continue
        count += 1
        drive.upload_resumable(
            anthems_id, "ANTHEM_QC - %s - %02d.jpg" % (title, count),
            os.path.join(frames_dir, fn), "image/jpeg")
    return count


def _review_upload_impl(root_folder_id):
    """Sigurd, 02.12.2026: publish ONLY what the 2-hourly run reviewed
    ok. Reads ANTHEM_QUEUE.json pending_review + review verdicts; approved
    renders are uploaded to YouTube (private + publishAt at the next free
    live slot), recorded in SCHEDULE.json and marked done. Keys the run
    rejected (qc_failures) are dropped from pending_review."""
    import os
    import tempfile
    from worker.integrations import drive_client
    from worker.integrations import youtube_client
    drive = drive_client.DriveWriter()
    anthems_id = _ensure_child_folder(drive, root_folder_id, ANTHEM_FOLDER_NAME)
    queue, queue_fid = _read_or_create(drive, anthems_id, ANTHEM_QUEUE_FILE, {})
    pending = queue.get("pending_review") or {}
    review = queue.get("review") or {}
    failures = queue.get("qc_failures") or {}
    results = {"uploaded": [], "rejected_dropped": [], "still_pending": [],
               "errors": []}
    for key in list(pending.keys()):
        if key in failures:
            pending.pop(key)
            results["rejected_dropped"].append(key)
    if results["rejected_dropped"]:
        _queue_write(drive, anthems_id, queue, queue_fid,
                     deletes=[("pending_review", k)
                              for k in results["rejected_dropped"]])
    if not youtube_client.credentials_available():
        results["youtube_credentials"] = False
        return results
    uploader = youtube_client.YouTubeUploader()
    for key, item in list(pending.items()):
        if review.get(key) != "ok":
            results["still_pending"].append(key)
            continue
        if not item.get("drive_file_id"):
            continue
        sched, sched_fid, _yterr = _read_schedule_live(drive, anthems_id)
        slot = _next_publish_slot(sched)
        if not slot:
            results["no_free_slot"] = True
            break
        workdir = tempfile.mkdtemp(prefix="review-upload-")
        mp4_path = os.path.join(workdir, "anthem.mp4")
        drive.download_file(item["drive_file_id"], mp4_path)
        log = {}
        if item.get("render_log_id"):
            try:
                log = drive.read_json(item["render_log_id"]) or {}
            except Exception:
                log = {}
        meta = log.get("youtube") or {}
        try:
            res = uploader.upload_video(
                mp4_path, meta.get("title") or item.get("title") or key,
                meta.get("description") or "", meta.get("tags") or [],
                publish_at=slot)
        except Exception as exc:
            results["errors"].append(
                {"key": key, "error": youtube_client.describe_error(exc)})
            continue
        vid = res.get("id")
        try:
            playlist_id = uploader.ensure_playlist(item.get("country") or key)
            uploader.add_to_playlist(playlist_id, vid)
        except Exception:
            pass
        try:
            _live = {v.get("video_id") for v in uploader.list_scheduled_videos()}
            log["yt_verified"] = vid in _live
        except Exception:
            pass
        log["youtube_uploaded"] = True
        log["youtube_video_id"] = vid
        log["scheduled_publish_at"] = slot
        log["reviewed_by"] = "2h-run"
        entries = sched.get("entries") or []
        entries.append({"key": key,
                        "title": meta.get("title") or item.get("title") or key,
                        "youtube_video_id": vid, "publish_at": slot})
        cutoff = _oslo_now() - timedelta(days=14)
        sched["entries"] = [e for e in entries
                            if (_parse_iso(e.get("publish_at")) or _oslo_now()) > cutoff]
        _write_json(drive, anthems_id, SCHEDULE_FILE, sched, sched_fid)
        queue.setdefault("done", {})[key] = _oslo_today()
        pending.pop(key, None)
        review.pop(key, None)
        _queue_write(drive, anthems_id, queue, queue_fid,
                     updates=[("done", key, _oslo_today())],
                     deletes=[("pending_review", key), ("review", key)])
        results["uploaded"].append(
            {"key": key, "video_id": vid, "publish_at": slot})
    return results


# ----------------------------------------------------------------- workflow

@workflow.define(name="render_album_video", execution_timeout=timedelta(hours=6))
class RenderAlbumVideo:
    @workflow.entrypoint
    async def run(self, params: RenderParams) -> dict:
        if params.mode == "selftest":
            return await selftest_activity()

        if params.mode == "render_album":
            return await render_album_activity(
                params.album_folder_id, params.test_seconds
            )

        if params.mode == "anthem":
            return await anthem_activity(
                params.root_folder_id, params.country, params.test_seconds
            )

        if params.mode == "review_upload":
            # 13.12.2026 fix (To-Do entry 34, bug 1): review_upload takes
            # the same scan_lock as a scan, so a scheduled scan starting
            # on the hour cannot run it concurrently and upload the same
            # render twice (13.12 Cuba duplicate b8WEXrvih9o).
            lock = await scan_lock_activity(params.root_folder_id)
            if not lock.get("acquired"):
                return {"scan_lock": "held by another execution; review_upload skipped"}
            try:
                return await review_upload_activity(params.root_folder_id)
            finally:
                await scan_unlock_activity(params.root_folder_id)

        if params.mode == "reschedule":
            return await reschedule_activity(params.root_folder_id)

        # scan (Sigurd, 02.12: publish reviewed items first, then refill)
        # 13.12.2026 fix (To-Do entry 34, bug 1): the scan takes the
        # scan_lock BEFORE review_upload and holds it for the whole run,
        # so a scheduled scan can never race a manual review_upload or
        # another scan (13.12 Cuba double-upload). The stale-lock TTL
        # covers a crashed scan.
        lock = await scan_lock_activity(params.root_folder_id)
        if not lock.get("acquired"):
            return {"scan_lock": "held by another execution; scan skipped"}
        review_res = await review_upload_activity(params.root_folder_id)
        found = await scan_activity(params.root_folder_id)
        results = {
            "to_render": len(found["to_render"]),
            "to_upload": len(found["to_upload"]),
            "rendered": [],
            "youtube": [],
        }
        # Sigurd, 02.12 PUSH MODE (unverified until ~January): national
        # anthems at full speed AND finish the albums that are already
        # written (folders with a RENDER.json marker). The pipeline never
        # starts new albums itself — only marked folders render. After
        # verification, revert to deferring albums while anthems are
        # pending (see git history).
        pending = await anthem_queue_pending_activity(params.root_folder_id)
        results["pending_anthems"] = pending
        for album in found["to_render"][: max(0, params.max_albums)]:
            results["rendered"].append(
                await render_album_activity(
                    album["folder_id"], params.test_seconds
                )
            )
        if params.test_seconds:
            return results
        for job in found["to_upload"]:
            results["youtube"].append(await youtube_retry_activity(job))

        # Scheduled buffer (Sigurd 01.12; 10 days from 02.12): keep the
        # channel SCHEDULE_TARGET_DAYS videos ahead; refill from the
        # anthem/song queue when short, idle when full. Explicit country
        # = direct order, bypasses it.
        if params.country:
            results["anthem"] = await anthem_activity(
                params.root_folder_id, params.country, params.test_seconds
            )
            return results

        # 01.12 fix (Sigurd's order): a single failed item no longer
        # kills the refill. Per-item failures (key present) advance to
        # the next queue item; systemic failures (no key: credentials,
        # footage, rate-limit) stop after 3 consecutive skips.
        # 07.12.2026 fix: never let two scans render at once — parallel
        # ffmpeg 1080p encodes OOM the container (rc=-9 SIGKILL mid-encode,
        # seen 07.12 11:29/11:30 when two scans overlapped). Drive lock is
        # already held from the top of the scan (13.12 bug-1 fix).
        refill = []
        skip_keys = []
        failures = 0
        successes = 0
        while successes < MAX_SCHEDULED_RENDERS_PER_RUN and failures < 3:
            status = await buffer_status_activity(params.root_folder_id)
            results["buffer"] = {
                "scheduled_future": status["scheduled_future"],
                "missing": status["missing"],
                "target_days": status["target_days"],
            }
            if status["missing"] <= 0 or not status["next_slot"]:
                break
            res = await anthem_activity(
                params.root_folder_id, "", 0, status["next_slot"],
                skip_keys=skip_keys or None,
            )
            refill.append(res)
            if res.get("skipped"):
                failures += 1
                if res.get("key"):
                    skip_keys.append(res["key"])
                continue
            failures = 0
            successes += 1
            # stop the refill when YouTube throttles us (daily quota or
            # the unverified-account upload limit); the next scan retries
            yerr = str(res.get("youtube_error") or "").lower()
            if "quota" in yerr or "uploadlimit" in yerr:
                break
        await scan_unlock_activity(params.root_folder_id)
        results["scheduled_refill"] = refill
        return results



