#!/usr/bin/env python3
"""Discover candidate speaker recordings on Wikimedia Commons (stdlib only)."""

import argparse
import html
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "RingtoneVoiceDiscovery/0.2 (https://github.com/viktis1/k8sprjs; research prototype)"
DEFAULT_PEOPLE = ["Tom Kenny", "Daniel Radcliffe", "Emma Watson"]


def plain(value):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value or "")).split())


def query_api(params, endpoint=API):
    url = endpoint + "?" + urlencode({"format": "json", "formatversion": 2, **params})
    for attempt in range(3):
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT})
            with urlopen(request, timeout=30) as response:
                result = json.load(response)
            if "error" in result:
                transient = result["error"].get("code") in ("search-too-busy", "maxlag", "ratelimited") or "too busy" in result["error"].get("info", "").lower()
                if transient and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(result["error"].get("info", str(result["error"])))
            return result
        except HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            time.sleep(2 ** attempt)
        except URLError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def candidate(person, page):
    infos = page.get("imageinfo", page.get("videoinfo", []))
    if not infos:
        return None
    info = infos[0]
    mime = info.get("mime", "")
    media_type = info.get("mediatype", "")
    if not (mime.startswith(("audio/", "video/")) or media_type in ("AUDIO", "VIDEO")):
        return None
    metadata = info.get("extmetadata", {})

    def field(name):
        return plain(metadata.get(name, {}).get("value", ""))

    duration = info.get("duration") or next((item.get("value") for item in info.get("metadata", [])
                     if item.get("name") == "length"), None)
    media_url = info.get("url", "")
    derivatives = [d for d in info.get("derivatives", []) if d.get("src")
                   and d.get("type", "").startswith(("video/", "audio/"))]
    if derivatives and media_type == "VIDEO":
        derivative = min(derivatives, key=lambda d: d.get("bandwidth") or float("inf"))
        media_url = derivative["src"]
    description = field("ImageDescription")
    categories = field("Categories").casefold()
    if ("spoken word version of the wikipedia article" in description.casefold()
            or "spoken english wikipedia" in categories
            or "pronunciation" in page["title"].casefold()
            or page["title"].startswith("File:LL-Q")):
        return None
    # Ranking is a listening aid, not speaker verification.
    words = (page["title"] + " " + description).casefold()
    score = 2 if media_type == "AUDIO" or mime.startswith("audio/") else 0
    score += sum(word in words for word in ("speech", "interview", "address", "speaking"))
    score += 2 if person.casefold() in words else 0
    score -= 3 if any(word in words for word in ("tribute", "impersonat", "about ")) else 0
    return {
        "person_query": person,
        "page_id": page["pageid"],
        "title": page["title"],
        "source_page": info.get("descriptionurl", ""),
        "media_url": media_url,
        "original_media_url": info.get("url", ""),
        "mime": mime,
        "size_bytes": info.get("size") if media_url == info.get("url") else None,
        "duration_seconds": duration,
        "description": description,
        "artist": field("Artist"),
        "credit": field("Credit"),
        "license": field("LicenseShortName"),
        "license_url": field("LicenseUrl"),
        "attribution_required": field("AttributionRequired"),
        "restrictions": field("Restrictions"),
        "discovery_score": score,
        "speaker_verified": False,
    }


def discover(person, limit, include_video):
    seen = set()
    candidates = []
    kinds = ["audio", "video"] if include_video else ["audio"]
    for kind in kinds:
        continuation = {}
        while True:
            result = query_api({
                "action": "query", "generator": "search", "gsrnamespace": 6,
                "gsrsearch": f'"{person}" filetype:{kind}', "gsrlimit": min(limit, 50),
                "prop": "imageinfo", "iiprop": "url|size|mime|mediatype|metadata|extmetadata",
                **continuation,
            })
            for page in result.get("query", {}).get("pages", []):
                clip = candidate(person, page)
                if clip and clip["page_id"] not in seen:
                    seen.add(clip["page_id"])
                    candidates.append(clip)
            continuation = result.get("continue", {})
            if not continuation or len(candidates) >= limit:
                break
            time.sleep(0.25)
        if len(candidates) >= limit:
            break
    return sorted(candidates, key=lambda clip: (-clip["discovery_score"], clip["title"]))[:limit]


def discover_spoken_voice(person, limit=10):
    """Use explicit P990 statements instead of matching media search keywords."""
    endpoint = "https://www.wikidata.org/w/api.php"
    if re.fullmatch(r"Q[1-9][0-9]*", person):
        entity_id = person
    else:
        matches = query_api({"action": "wbsearchentities", "search": person,
                             "language": "en", "type": "item", "limit": 5}, endpoint).get("search", [])
        exact = [match for match in matches if match.get("label", "").casefold() == person.casefold()]
        if len(exact) > 1:
            entities = query_api({"action": "wbgetentities", "ids": "|".join(m["id"] for m in exact),
                                  "props": "claims"}, endpoint)["entities"]
            exact = [match for match in exact if any(
                claim.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id") == "Q5"
                for claim in entities[match["id"]].get("claims", {}).get("P31", []))]
        if len(exact) != 1:
            choices = ", ".join(f"{match['id']} ({match.get('label', '')})" for match in matches)
            raise RuntimeError(f"Name is ambiguous or has no exact match; use a Wikidata QID. Candidates: {choices}")
        entity_id = exact[0]["id"]
    entity = query_api({"action": "wbgetentities", "ids": entity_id,
                        "props": "claims|labels", "languages": "en"}, endpoint)["entities"][entity_id]
    label = entity.get("labels", {}).get("en", {}).get("value", person)
    filenames = []
    for statement in entity.get("claims", {}).get("P990", []):
        if statement.get("rank") == "deprecated":
            continue
        filename = statement.get("mainsnak", {}).get("datavalue", {}).get("value")
        if not isinstance(filename, str):
            continue
        filenames.append(filename)
    return discover_files(label, entity_id, filenames[:limit], "Wikidata P990")


def discover_files(label, entity_id, filenames, method="Commons named-speaker recording", wiki="commons"):
    endpoint = {"commons": API, "enwiki": "https://en.wikipedia.org/w/api.php"}[wiki]
    recordings = []
    for filename in filenames:
        result = query_api({"action": "query", "titles": "File:" + filename, "redirects": 1,
                            "prop": "videoinfo", "viprop": "url|size|mime|mediatype|metadata|extmetadata|derivatives"}, endpoint)
        for page in result.get("query", {}).get("pages", []):
            clip = candidate(label, page)
            if clip:
                clip.update({"wikidata_id": entity_id, "discovery_method": method,
                             "speaker_verified": False})
                recordings.append(clip)
    return recordings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("people", nargs="*", help="Quoted names or Wikidata QIDs; defaults to example speakers")
    parser.add_argument("--limit", type=int, default=10, help="Maximum results per person (1–100)")
    parser.add_argument("--include-video", action="store_true", help="Also search videos containing speech")
    parser.add_argument("--source", choices=["spoken-voice", "search"], default="spoken-voice")
    parser.add_argument("--cast", type=Path, help="JSON cast list with wikidata_id and optional character_idea")
    parser.add_argument("--output", type=Path, default=Path("voice-candidates.json"))
    args = parser.parse_args()
    if not 1 <= args.limit <= 100:
        parser.error("--limit must be between 1 and 100")
    if args.cast and (args.people or args.source != "spoken-voice"):
        parser.error("--cast uses spoken-voice discovery and cannot be combined with names")
    default_cast = Path(__file__).with_name("audience-cast.json")
    if not args.cast and not args.people and args.source == "spoken-voice" and default_cast.exists():
        args.cast = default_cast
    cast = json.loads(args.cast.read_text()) if args.cast else []
    cast_by_id = {person["wikidata_id"]: person for person in cast}
    ideas = {person["wikidata_id"]: person.get("character_idea", "") for person in cast}
    people = list(dict.fromkeys([person["wikidata_id"] for person in cast] if args.cast else
                  args.people or (["Q299282", "Q38119", "Q173746"] if args.source == "spoken-voice" else DEFAULT_PEOPLE)))
    report = {"created_at": datetime.now(timezone.utc).isoformat(), "source": API,
              "candidates": [], "errors": []}
    for person in people:
        try:
            entry = cast_by_id.get(person, {})
            pinned_files = entry.get("media_files", entry.get("commons_files", []))
            if pinned_files:
                wiki = entry.get("wiki", "commons")
                clips = discover_files(entry["name"], person, pinned_files[:args.limit],
                                       f"Pinned named-speaker recording ({wiki})", wiki=wiki)
            else:
                clips = (discover_spoken_voice(person, args.limit) if args.source == "spoken-voice"
                         else discover(person, args.limit, args.include_video))
            for clip in clips:
                if clip.get("wikidata_id") in ideas:
                    clip["character_idea"] = ideas[clip["wikidata_id"]]
                    clip["known_for"] = entry.get("known_for", "")
            report["candidates"].extend(clips)
            print(f"{person}: {len(clips)} candidates", file=sys.stderr)
        except (URLError, RuntimeError, ValueError, TimeoutError) as exc:
            report["errors"].append({"person": person, "error": str(exc)})
            print(f"{person}: {exc}", file=sys.stderr)
        time.sleep(0.25)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(f"Saved {len(report['candidates'])} candidates to {args.output}")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
