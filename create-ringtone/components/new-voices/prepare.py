#!/usr/bin/env python3
"""Download candidates and export short, speech-dense WAV previews."""

import argparse
import array
import html
import json
import math
import re
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from discover import USER_AGENT

RATE = 16000
FRAME_SECONDS = 0.03
FRAME_SAMPLES = 480


def speech_windows(flags, minimum=3, maximum=10, gap=0.45):
    """Group speech frames, tolerate short pauses, and split long runs."""
    voiced = [i for i, flag in enumerate(flags) if flag]
    if not voiced:
        return []
    groups = []
    start = end = voiced[0]
    for index in voiced[1:]:
        if (index - end - 1) * FRAME_SECONDS > gap:
            groups.append((start, end + 1))
            start = index
        end = index
    groups.append((start, end + 1))
    windows = []
    max_frames = int(maximum / FRAME_SECONDS)
    for start, end in groups:
        for left in range(start, end, max_frames):
            right = min(end, left + max_frames)
            duration = (right - left) * FRAME_SECONDS
            density = sum(flags[left:right]) / (right - left)
            if duration >= minimum and density >= 0.8:
                windows.append((left, right, density))
    return windows


def download(url, destination, max_bytes):
    request = Request(url, headers={"User-Agent": USER_AGENT})
    response = None
    for attempt in range(3):
        try:
            response = urlopen(request, timeout=45)
            break
        except HTTPError as exc:
            if exc.code not in (429, 503) or attempt == 2:
                raise
            retry_after = exc.headers.get("Retry-After", "")
            if retry_after and not retry_after.isdigit():
                raise  # Leave date-based cooldowns to a later run.
            delay = max(15 * (attempt + 1), int(retry_after or 0))
            if delay > 60:
                raise
            time.sleep(delay)
    with response, destination.open("wb") as output:
        if int(response.headers.get("Content-Length", 0)) > max_bytes:
            raise RuntimeError("Recording exceeds download limit")
        total = 0
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError("Recording exceeds download limit")
            output.write(chunk)


def prepare_clip(source, output_dir, vad, args):
    with tempfile.TemporaryDirectory(prefix="voice-discovery-") as temporary:
        media = Path(temporary) / "source.media"
        pcm_file = Path(temporary) / "decoded.pcm"
        download(source["media_url"], media, args.max_download_mb * 1024 * 1024)
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-i", str(media), "-t", str(args.scan_seconds),
            "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", str(pcm_file),
        ], check=True, capture_output=True, timeout=120)
        pcm = pcm_file.read_bytes()
    frame_bytes = FRAME_SAMPLES * 2
    flags = [vad.is_speech(pcm[i:i + frame_bytes], RATE)
             for i in range(0, len(pcm) - frame_bytes + 1, frame_bytes)]
    ranked = []
    for start, end, density in speech_windows(flags, args.min_seconds, args.max_seconds):
        samples = array.array("h", pcm[start * frame_bytes:end * frame_bytes])
        if sys.byteorder != "little":
            samples.byteswap()
        clipping = sum(abs(sample) >= 32760 for sample in samples) / len(samples)
        rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples)) / 32768
        if clipping > 0.01 or rms < 0.003:
            continue
        ranked.append({"start_seconds": round(start * FRAME_SECONDS, 3),
                       "end_seconds": round(end * FRAME_SECONDS, 3),
                       "speech_fraction": round(density, 4), "clipping_fraction": round(clipping, 5),
                       "rms_dbfs": round(20 * math.log10(rms), 2),
                       "score": round(density - clipping * 10, 5),
                       "start_frame": start, "end_frame": end})
    ranked.sort(key=lambda item: (-item["score"], item["start_seconds"]))
    exported = []
    person = re.sub(r"[^\w-]+", "-", source["person_query"]).strip("-")
    for index, result in enumerate(ranked[:args.clips_per_recording]):
        filename = f"{person}-{source['page_id']}-{index + 1}.wav"
        start = result.pop("start_frame")
        end = result.pop("end_frame")
        with wave.open(str(output_dir / filename), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(RATE)
            output.writeframes(pcm[start * frame_bytes:end * frame_bytes])
        exported.append({**source, **result, "clip_file": filename,
                         "duration_seconds": round((end - start) * FRAME_SECONDS, 3),
                         "speaker_verified": False})
    return exported


def write_preview(report, path):
    cards = []
    for clip in report["clips"]:
        esc = lambda value: html.escape(str(value), quote=True)
        cards.append(f'<article><h2>{esc(clip["person_query"])}</h2>'
                     f'<p>{esc(clip.get("known_for", ""))}</p>'
                     f'<p>{esc(clip.get("character_idea", ""))}</p>'
                     f'<audio controls preload="none" src="{esc(clip["clip_file"])}"></audio>'
                     f'<p>{clip["duration_seconds"]}s · speech frames {clip["speech_fraction"]:.0%}'
                     f' · source {clip["start_seconds"]}–{clip["end_seconds"]}s</p>'
                     f'<p><a href="{esc(clip["source_page"])}">Source</a> · {esc(clip.get("license", ""))}</p>'
                     f'<details><summary>Attribution</summary>{esc(clip.get("artist", ""))}'
                     f'<br>{esc(clip.get("credit", ""))}</details></article>')
    path.write_text('<!doctype html><meta charset="utf-8"><title>Voice auditions</title>'
                    '<style>body{font:16px system-ui;max-width:760px;margin:40px auto;padding:20px}'
                    'article{padding:20px;border:1px solid #ccc;border-radius:12px;margin:20px 0}'
                    'audio{width:100%}input{box-sizing:border-box;width:100%;padding:12px;font:inherit}'
                    '</style><h1>Voice auditions</h1>'
                    f'<p>{len(set(c["person_query"] for c in report["clips"]))} voices · {len(cards)} clips</p>'
                    '<label for="search">Find a voice or character idea</label>'
                    '<input id="search" type="search" placeholder="Try wizard, narrator, professor…">'
                    '<p>Speech detection selects candidates. Listen to confirm speaker, music, '
                    'background noise and cut boundaries.</p>' + "".join(cards)
                    + '<script>document.getElementById("search").addEventListener("input",function(){'
                    'const query=this.value.toLowerCase();document.querySelectorAll("article").forEach('
                    'card=>{card.hidden=!card.textContent.toLowerCase().includes(query)})});</script>', encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidates", type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path("auditions"))
    parser.add_argument("--min-seconds", type=float, default=3)
    parser.add_argument("--max-seconds", type=float, default=10)
    parser.add_argument("--clips-per-recording", type=int, default=3)
    parser.add_argument("--scan-seconds", type=int, default=300)
    parser.add_argument("--max-download-mb", type=int, default=64)
    parser.add_argument("--request-delay", type=float, default=3, help="Seconds between recording downloads")
    args = parser.parse_args()
    if not 0 < args.min_seconds <= args.max_seconds or args.max_seconds < FRAME_SECONDS:
        parser.error("Require 0 < min-seconds <= max-seconds and max-seconds >= 0.03")
    if min(args.clips_per_recording, args.scan_seconds, args.max_download_mb) <= 0:
        parser.error("Clip count, scan length and download size must be positive")
    if args.request_delay < 0:
        parser.error("--request-delay must be non-negative")
    try:
        import webrtcvad
    except ImportError:
        parser.error("Install requirements.txt first (webrtcvad-wheels)")
    sources = json.loads(args.candidates.read_text())["candidates"]
    args.output_dir.mkdir(parents=True, exist_ok=True)
    report = {"settings": {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
              "clips": [], "recordings": [], "errors": []}
    for source in sources:
        try:
            clips = prepare_clip(source, args.output_dir, webrtcvad.Vad(3), args)
            report["clips"].extend(clips)
            report["recordings"].append({"title": source["title"], "clips_exported": len(clips)})
            print(f"{source['person_query']}: {len(clips)} clips", flush=True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            report["errors"].append({"title": source["title"], "error": str(exc)})
            print(f"{source['person_query']}: {exc}", file=sys.stderr)
        (args.output_dir / "manifest.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        write_preview(report, args.output_dir / "index.html")
        time.sleep(args.request_delay)
    if not sources:
        (args.output_dir / "manifest.json").write_text(json.dumps(report, indent=2) + "\n")
        write_preview(report, args.output_dir / "index.html")
    print(f"{len(report['clips'])} clips: {args.output_dir / 'index.html'}")
    return 1 if report["errors"] or not report["clips"] else 0


if __name__ == "__main__":
    sys.exit(main())
