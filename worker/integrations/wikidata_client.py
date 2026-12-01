"""Wikidata anthem catalog.

Sovereign states (P31 = Q3624078) -> anthem (P85) -> audio recording
(P51). One deterministic SPARQL query returns the full catalog; the
caller caches it in Drive.
"""
import urllib.parse

import requests

SPARQL_ENDPOINT = "https://query.wikidata.org/sparql"
UA = {"User-Agent": "EE-Music-video-pipeline/1.0 (managed workflow)"}

SPARQL = """
SELECT ?countryLabel ?anthemLabel ?audio WHERE {
  ?country wdt:P31 wd:Q3624078 .
  ?country wdt:P85 ?anthem .
  ?anthem wdt:P51 ?audio .
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,nb,no". }
}
"""


def file_title_from_audio_url(url):
    """Turn a Commons FilePath/Upload URL into a 'File:...' title."""
    name = url.rstrip("/").split("/")[-1]
    return "File:" + urllib.parse.unquote(name)


def fetch_anthem_catalog():
    """Return [{country, anthem, audio_file}, ...] sorted by country."""
    r = requests.get(
        SPARQL_ENDPOINT,
        params={"format": "json", "query": SPARQL},
        headers=UA,
        timeout=90,
    )
    r.raise_for_status()
    rows = r.json()["results"]["bindings"]
    catalog = {}
    for row in rows:
        country = row.get("countryLabel", {}).get("value", "").strip()
        anthem = row.get("anthemLabel", {}).get("value", "").strip()
        audio = row.get("audio", {}).get("value", "").strip()
        if not country or not audio:
            continue
        catalog[country] = {
            "country": country,
            "anthem": anthem or ("%s national anthem" % country),
            "audio_file": file_title_from_audio_url(audio),
        }
    return [catalog[k] for k in sorted(catalog)]
