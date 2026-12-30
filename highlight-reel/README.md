# highlight-reel

Cuts a fast, beat-locked 9:16 highlight reel out of a year of phone footage.
One file, `reel.py`. It does the mechanical parts (indexing, contact sheets,
colour, beat grid, render, checks). Choosing the shots is done by eye, on the
sheets it makes.

## Needs

- `ffmpeg` and `ffprobe` on the PATH (`brew install ffmpeg`)
- Python 3.9+ with `numpy` and `Pillow`
- Reading an Apple Photos library: `osxphotos` (needs Python 3.10+), and the
  terminal or app that runs it allowed to read Photos (macOS asks once; if it
  does not, System Settings > Privacy & Security > Full Disk Access)

```bash
python3 -m venv ~/.venvs/reel && ~/.venvs/reel/bin/pip install numpy pillow osxphotos
```

```bash
~/.venvs/reel/bin/python reel.py doctor
```

`doctor` also pushes known colours through the local ffmpeg and back. If the
two "colour path" lines say ok, iPhone HDR footage will come out as natural SDR
on this machine. If one fails, stop: the ffmpeg build handles colour
differently and every frame would be off.

## The run, start to finish

Work in a folder outside the Photos library and outside any git repository.
Nothing here writes to the library.

### 1. Index the year

```bash
python reel.py photos-index --year 2026 --out photos.jsonl
```

Reads the library database only (a minute or two for ten thousand items) and
prints the people, labels, places and month counts it found. Those are the
words to use in the next step. For a plain folder of files use
`python reel.py scan FOLDER --year 2026 --out index.jsonl` instead and skip to
step 3.

### 2. Thin it

```bash
python reel.py shortlist --index photos.jsonl --out short.jsonl \
  --person "Name In People Album" --want hik,pool,beach,gym,grill,park \
  --per-month 80 --per-day 12
```

Drops screenshots, screen recordings, documents, clips under 1.5 s or over
4 minutes, and videos with no camera data (edited exports, downloads). Ranks the
rest on what the library already knows (favourites, Apple's own picture score,
named people, matching labels and places, video over still) and keeps the top
of each day and month so the whole year stays represented. `--want` words match
inside labels, places, albums and keywords, so a stem like `hik` catches
"Hiking". The printed table shows what each month kept. A thin month means
loosen the caps or add words, not that nothing happened.

### 3. Look

```bash
python reel.py sheet --index short.jsonl --previews --out sheets --cols 10 --rows 5
```

`--previews` uses the library's own small copies: one cell per item, quick, and
it works for originals that are still in iCloud. Labels read `#id`, `*` for a
favourite, `v12s` for a 12-second video. Read every sheet and note the ids worth
a closer look. Reject by eye what metadata cannot see: captioned exports,
talking-to-camera takes, other people's children, anything unflattering.

### 4. Get the originals of the picks

```bash
python reel.py uuids --index short.jsonl --ids 3,17,20-25 --out picks.txt
```

```bash
osxphotos export media --uuid-from-file picks.txt --download-missing --filename "{uuid}"
```

Check `osxphotos help export` for the flags on the installed version
(`--use-photokit` makes iCloud downloads quicker, and `--skip-original-if-edited`
keeps only the edited version of an item that was trimmed or cropped in Photos).
Allow roughly 100 to 300 MB per minute of 4K video. Then index what
arrived:

```bash
python reel.py scan media --out media.jsonl
```

### 5. Find the moment inside each clip

```bash
python reel.py sheet --index media.jsonl --frames 6 --out sheets_media
```

```bash
python reel.py score --index media.jsonl --out scores.jsonl
```

`score` gives the liveliest, steadiest, sharpest second of each clip (three
candidates, with times). It is for choosing the in-point of a clip already
chosen by eye. It cannot tell a good moment from a busy one, so do not use it
to choose clips. To see exact frames around a candidate:
`python reel.py sheet media/X.MOV --times 3.0 3.5 4.0 4.5 --out look`.

### 6. Music and the beat grid

With a track:

```bash
python reel.py beats --audio song.m4a --out beats.json
```

Prints the tempo, whether it is steady, the loudness of every 8 beats and the
beat where the track lifts the most. Start the reel on a bar line at or just
before that lift (`"beats": {"file": "beats.json", "start_beat": 32}`). If the
tempo comes back at half or double what the song plainly is, add `--hint` with
the right figure. The bar-line guess is only a guess on four-on-the-floor
tracks.

Without a track yet: `"beats": {"bpm": 120}` and, to watch a draft with a
pulse, `python reel.py scratch --bpm 120 --bars 16 --out scratch.wav`. The
scratch beat is a metronome with chords. It is not a soundtrack.

### 7. Write the edit list, render, check

```bash
python reel.py render edl.json --out draft.mp4 --draft
```

```bash
python reel.py render edl.json --out reel.mp4
```

```bash
python reel.py verify reel.mp4 --edl edl.json
```

`--draft` is half size and quick. `verify` checks the file (H.264, 9:16,
constant frame rate, SDR tag, AAC), that the frame count matches the edit, that
every cut sits on the beat grid, that there are no black or frozen frames, the
loudness (-14 LUFS) and true peak, and then finds the beat in the finished
file's own audio and reports how far the cuts sit from it. A `warn` there means
the picture and the music have drifted apart: check `music.start`.

`verify` cannot see whether a shot is good. After every render, look at it:

```bash
python reel.py storyboard reel.mp4 --out board.jpg
```

One numbered frame per shot on a single image. It is also the thing to hand
over with the reel, so changes can be asked for by number. For exact frames
around a cut: `python reel.py sheet reel.mp4 --times 0 0.5 1 1.5 2 --out look`.

## Edit list

JSON. Paths are relative to the edit list's folder; `src` is relative to
`media_root` or absolute.

```json
{
  "media_root": "media",
  "canvas": {"w": 1080, "h": 1920, "fps": 30},
  "look": {"contrast": 0.08, "sat": 1.08},
  "beats": {"file": "beats.json", "start_beat": 32},
  "music": {"file": "song.m4a", "gain_db": 0, "fade_out": 0.4},
  "defaults": {"video": {"zoom": [1.0, 1.03]}, "photo": {"zoom": [1.0, 1.1]}},
  "overlays": [
    {"text": "20\n26", "mode": "window", "bg": "#F4F1EA", "beats": [0, 2],
     "fit": 0.7, "leading": -0.2, "zoom": [7, 60]}
  ],
  "shots": [
    {"src": "A.MOV", "in": 0.6, "beats": 0.5},
    {"src": "B.MOV", "in": 2.0, "beats": 0.5},
    {"src": "C.MOV", "in": 0.4, "beats": 2.5, "note": "the title opens onto this one"},
    {"src": "D.MOV", "in": 1.6, "beats": 1, "bump": 0.04, "flash": 0.5},
    {"src": "E.HEIC", "beats": 1, "x": 0.4, "zoom": [1.0, 1.12]},
    {"src": "F.MOV", "in": 3.1, "beats": 4, "freeze": true, "zoom": [1.0, 1.12], "ease": "out", "flash": 0.7}
  ]
}
```

Top level

| key | meaning |
| --- | --- |
| `canvas` | output size and frame rate. Layout sizes are in these pixels; a draft scales them. |
| `look` | one grade for every shot: `contrast` (0.08), `sat` (1.08), `ev` (stops). HDR only: `hdr_exposure`, `hdr_knee`, `hdr_mix`. |
| `beats` | `{"bpm": 120, "offset": 0}` or `{"file": "beats.json", "start_beat": N}`. |
| `music` | `file`, `gain_db`, `fade_out` seconds. `start` defaults to the time of `start_beat`, which keeps it in sync; leave it out. |
| `nat_gain_db` | mix each clip's own sound under the music at this level. Leave out for music only. |
| `loudness` | target LUFS, default -14. |
| `defaults` | `zoom` and `bump` applied to every video or photo shot that does not set its own. |
| `end` | `{"fade_out": 0.3}` fades the last frames to black. A reel that loops reads better without. |

Shots, in order

| key | meaning |
| --- | --- |
| `src` | a video or a photo (HEIC included) |
| `beats` | length in beats (0.5, 1, 2 ...). Or `dur` in seconds, which takes later cuts off the grid. |
| `in` | where in the clip the shot starts, seconds |
| `speed` | 0.5 is half speed, 2 is double |
| `freeze` | hold the frame at `in` like a photo |
| `x`, `y`, `punch` | which part of the frame fills 9:16 (0 to 1, default centre), and a crop-in factor |
| `zoom` | `[start, end]` scale across the shot, with `ease`: `linear`, `in`, `out`, `inout` |
| `pan` | `[[x0, y0], [x1, y1]]` drift of the zoomed view |
| `bump` | a quick push-in on the cut that settles in 0.2 s, e.g. 0.04 |
| `flash`, `flash_len` | white flash on the cut, 0 to 1, and its length in seconds |
| `ev` | exposure for this shot only, stops |
| `audio_db` | this shot's own sound at this level, overriding `nat_gain_db` |

Overlays

| key | meaning |
| --- | --- |
| `text` | `\n` for a line break |
| `mode` | `normal` burns text over the picture. `window` fills the frame with `bg` and cuts the text out, so the footage plays inside the letters. |
| `beats` or `t` | `[from, to]` in beats from the start of the reel, or in seconds |
| `fit` or `size` | `fit` is the share of the frame width the text spans (best: it does not depend on the font). `size` is in canvas pixels. |
| `font`, `font_index` | path to a font file; index picks a face inside a `.ttc` |
| `x`, `y`, `leading` | centre of the text block, 0 to 1; line spacing as a share of the size (negative tightens) |
| `fill`, `stroke`, `stroke_fill`, `shadow` | `normal` mode only |
| `fade_in`, `fade_out` | seconds |
| `zoom` | `window` mode: `[frames, scale]` flies the camera through a letter over the last frames, opening onto the shot underneath |

## Cutting notes

- Lengths in whole and half beats. One beat per shot is the working pace at
  120 bpm; a run of half-beats lifts the energy; give a hero shot two to four.
- Short reels are watched to the end and loop. Put the best material first.
- A `window` title for the first two beats, with three half-beat flashes behind
  it and a longer fourth shot it can open onto, reads in under a second.
- Keep faces out from under text. For a `window` title choose wide or
  faceless shots for the flashes.
- Phone clips are often shot holding still for a second before anything
  happens. Start after that.
- The render reports `WARNING` when an in-point runs past the end of a clip.
  Fix those; do not ship a frozen tail.

## What it does to the picture

iPhone video is 10-bit HDR (HLG, BT.2020). It is converted to SDR Rec.709
with a fixed transform baked into a 3D LUT: HLG to scene light, reference white
normalised, gamut mapped with luminance kept, a soft shoulder for highlights,
then one gentle contrast and saturation grade shared by every shot. SDR clips
and photos get the same grade, so mixed sources sit together. Output is H.264
High, yuv420p, 30 fps, AAC 256k.
