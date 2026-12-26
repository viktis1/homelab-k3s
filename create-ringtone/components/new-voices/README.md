# Short voice auditions

Discover recordings explicitly linked to people by Wikidata's **P990 spoken
voice** property, then export short speech-dense WAV candidates. Names are
matched exactly and disambiguated to humans; use a Wikidata QID if multiple
people share the name. Missing P990 recordings yield no matches rather than
silently switching to broad search.

```bash
cd create-ringtone/components/new-voices
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
python3 discover.py --output voice-candidates.json
.venv/bin/python prepare.py voice-candidates.json
# Open auditions/index.html in your browser.
```

Requires Python 3.10+ and `ffmpeg` on PATH. With no names, discovery uses
`audience-cast.json`: a collection aimed at 2000s childhood / 2010s teen nostalgia.
Custom examples:

```bash
python3 discover.py "John Cena" "Taylor Swift"
python3 discover.py Q44437 Q26876
.venv/bin/python prepare.py voice-candidates.json --min-seconds 5 --max-seconds 10 --clips-per-recording 2
```

Preparation downloads at most 64 MiB per recording, scans its first 300 seconds,
decodes to mono 16 kHz PCM, and runs aggressive WebRTC voice activity detection
on 30 ms frames. It groups speech across pauses up to 450 ms, splits long groups
at 10 seconds, and rejects windows shorter than 3 seconds, below 80% speech
frames, near-silent, or with more than 1% clipped samples. It exports up to three
ranked clips per recording. Longer groups can be cut mid-word; listen to the
boundaries before using them as references.

Outputs:

- `auditions/index.html`: local playback of each exported clip.
- `auditions/*.wav`: 3–10 second reference candidates.
- `auditions/manifest.json`: exact source offsets, speech-frame fraction,
  clipping fraction, RMS level, source URL, attribution and license metadata.

Speech-frame fraction is a detector measurement, **not an accuracy score**.
WebRTC VAD can mistake music or noise for speech. It does not separate speakers,
verify identity, transcribe speech, or establish voice-cloning permission. P990
provides a more specific source association, not verified ground truth. Listen
before marking a clip as verified. Downloads and previews remain local; there
are no RustFS uploads, public voice registration, or cluster changes.

The broad-search route remains available for recordings missing from P990:

```bash
python3 discover.py "Barack Obama" --source search --include-video --output /tmp/search-candidates.json
.venv/bin/python prepare.py /tmp/search-candidates.json --output-dir /tmp/search-auditions
```

Per-recording failures are retained in the manifest; processing continues.
Preparation exits 1 on errors or no usable clips; discovery exits 1 on API errors.

```bash
python3 -m unittest discover -s . -p 'test_*.py'
```

References: [P990 usage](https://www.wikidata.org/wiki/Property:P990),
[Commons API](https://commons.wikimedia.org/wiki/Commons:API/MediaWiki).

## Audience collection

`audience-cast.json` replaces the previous cast. The editorial target is people
born around 2000 and people who were teenagers during the 2010s: childhood
cartoons and games, internet personalities, movie franchises, pop, and memes.
`known_for` records the association; `character_idea` suggests a comic ringtone
role. These are editorial casting suggestions, not measured audience rankings.

```bash
python3 discover.py --cast audience-cast.json --output voice-candidates.json
.venv/bin/python prepare.py voice-candidates.json --min-seconds 3 --max-seconds 10
```

Entries normally use P990. Where a suitable named-speaker recording exists on
Commons without P990, `commons_files` pins that exact source instead of searching
broadly. `media_files` with `wiki: "enwiki"` supports a specifically selected local
Wikipedia audio sample. Original source URLs and license metadata remain attached;
Wikipedia fair-use samples are not freely licensed. Video sources use the smallest
available transcode to avoid downloading full-resolution footage. Article narration
and pronunciation files are excluded. The clips remain real recorded speech: an actor's interview is not a
verified performance of their cartoon or film character. Identity and clean
speech boundaries still need a listening check.

The audition page supports searching by speaker, cultural association or
character idea. The manifest records which sources yielded usable extracts.
Downloads are spaced three seconds apart (`--request-delay`); transient 429/503
responses are retried with a cooldown. Longer server cooldowns are left for a
later run. Each recording gets a fresh speech detector so prior recordings do
not affect its initial detection state.
