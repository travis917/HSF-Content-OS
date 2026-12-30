#!/usr/bin/env python3
"""reel.py - cut a fast, beat-locked vertical highlight reel out of phone footage.

One file, no framework. Needs ffmpeg + ffprobe on PATH (or FFMPEG / FFPROBE set),
Python 3.9+, numpy and Pillow. Optional: pillow-heif (HEIC photos off a Mac) and
osxphotos (reading an Apple Photos library).

    reel.py doctor                      check the tools this needs, and the colour path
    reel.py scan DIR --out index.jsonl  index a folder of clips and photos
    reel.py photos-index --year 2026    index an Apple Photos library (macOS)
    reel.py shortlist ...               thin a library index to the items worth a look
    reel.py uuids ...                   the library ids of chosen items, for exporting
    reel.py sheet ...                   contact sheets, to choose shots by eye
    reel.py score FILES...              find the liveliest, steadiest second in each clip
    reel.py beats --audio song.mp3      beat grid from a track (or --bpm 120)
    reel.py scratch --bpm 122           placeholder beat, to judge pacing only
    reel.py render edl.json --out x.mp4 build the reel from an edit list
    reel.py verify x.mp4 --edl edl.json check the file that came out
    reel.py storyboard x.mp4 --out b.jpg one numbered frame per shot, to ask for swaps by number

See README.md for the edit-list format.
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", "ffprobe")
CACHE = os.environ.get("REEL_CACHE", os.path.join(tempfile.gettempdir(), "reel-cache"))

VIDEO_EXT = {".mov", ".mp4", ".m4v", ".avi", ".mts", ".3gp", ".mkv"}
PHOTO_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".webp"}
SR = 48000
_LUT_LOCK = threading.Lock()
LUMA = np.array([0.2126, 0.7152, 0.0722])
M2020_709 = np.array([[1.660491, -0.587641, -0.072850],
                      [-0.124550, 1.132900, -0.008349],
                      [-0.018151, -0.100579, 1.118730]])
BICUBIC = getattr(Image, "Resampling", Image).BICUBIC
LANCZOS = getattr(Image, "Resampling", Image).LANCZOS
BILINEAR = getattr(Image, "Resampling", Image).BILINEAR


def die(msg):
    sys.exit("reel: " + msg)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ----------------------------------------------------------------------------
# probing
# ----------------------------------------------------------------------------

def _ratio(s):
    try:
        n, d = str(s).split("/")
        return float(n) / float(d) if float(d) else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def _photo_meta(path):
    """Capture date, GPS and display size of a still, as far as Pillow can read them."""
    out = {}
    try:
        with Image.open(path) as im:
            w, h = im.size
            ex = im.getexif()
            if ex.get(0x0112, 1) in (5, 6, 7, 8):
                w, h = h, w
            out["w"], out["h"] = w, h
            sub = ex.get_ifd(0x8769) if hasattr(ex, "get_ifd") else {}
            raw = sub.get(0x9003) or sub.get(0x9004) or ex.get(0x0132)
            if raw:
                out["date"] = str(raw).strip().replace(":", "-", 2).replace(" ", "T")
            gps = ex.get_ifd(0x8825) if hasattr(ex, "get_ifd") else {}
            if gps.get(2) and gps.get(4):
                def deg(v, ref):
                    d = float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
                    return -d if ref in ("S", "W") else d
                out["lat"] = round(deg(gps[2], gps.get(1, "N")), 5)
                out["lon"] = round(deg(gps[4], gps.get(3, "E")), 5)
    except Exception:
        pass
    return out


def probe(path):
    """Everything the other steps need to know about one media file."""
    ext = os.path.splitext(path)[1].lower()
    st = os.stat(path)
    info = {"path": path, "name": os.path.basename(path), "size": st.st_size}
    if ext in PHOTO_EXT:
        info["kind"] = "photo"
        info.update(_photo_meta(path))
        if "w" not in info:                      # HEIC without pillow-heif: let ffprobe try
            try:
                d = json.loads(subprocess.run(
                    [FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", path],
                    capture_output=True, text=True).stdout or "{}")
                v = max((s for s in d.get("streams", []) if s.get("codec_type") == "video"),
                        key=lambda s: int(s.get("width", 0)) * int(s.get("height", 0)), default=None)
                if v:
                    info["w"], info["h"] = int(v["width"]), int(v["height"])
            except Exception:
                pass
        info.setdefault("date", datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%dT%H:%M:%S"))
        return info
    r = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("ffprobe failed on %s: %s" % (path, r.stderr.strip()[:200]))
    d = json.loads(r.stdout)
    fmt = d.get("format", {})
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    vs = [s for s in d.get("streams", []) if s.get("codec_type") == "video"
          and not (s.get("disposition") or {}).get("attached_pic")]
    auds = [s for s in d.get("streams", []) if s.get("codec_type") == "audio"]
    info["kind"] = "video" if vs else "audio"
    info["dur"] = float(fmt.get("duration") or 0)
    # first audio stream ffmpeg can actually decode (iPhones add a spatial 'apac' track it cannot)
    info["audio"] = next((i for i, s in enumerate(auds) if s.get("codec_name") not in (None, "unknown", "none")), None)
    if vs:
        v = vs[0]
        rot = 0
        for sd in v.get("side_data_list") or []:
            if "rotation" in sd:
                rot = int(round(float(sd["rotation"])))
        if not rot and (v.get("tags") or {}).get("rotate"):
            rot = -int(v["tags"]["rotate"])
        w, h = int(v["width"]), int(v["height"])
        if abs(rot) % 180 == 90:
            w, h = h, w
        trc = v.get("color_transfer") or ""
        info.update({
            "w": w, "h": h, "rot": rot, "codec": v.get("codec_name"),
            "fps": round(_ratio(v.get("avg_frame_rate")) or _ratio(v.get("r_frame_rate")), 3),
            "hdr": "hlg" if trc == "arib-std-b67" else "pq" if trc == "smpte2084" else None,
            "matrix": v.get("color_space") or "", "range": v.get("color_range") or "",
        })
        if float(v.get("duration") or 0) > 0:
            info["dur"] = float(v["duration"])
    cd = tags.get("com.apple.quicktime.creationdate")
    if cd:
        info["date"] = cd[:19]                  # already local time
    elif tags.get("creation_time"):
        try:
            t = datetime.strptime(tags["creation_time"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            info["date"] = t.astimezone().strftime("%Y-%m-%dT%H:%M:%S")
            info["date_utc"] = True
        except ValueError:
            pass
    info.setdefault("date", datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%dT%H:%M:%S"))
    loc = tags.get("com.apple.quicktime.location.iso6709")
    m = re.match(r"([+-]\d+\.?\d*)([+-]\d+\.?\d*)", loc or "")
    if m:
        info["lat"], info["lon"] = round(float(m.group(1)), 5), round(float(m.group(2)), 5)
    if tags.get("com.apple.quicktime.model"):
        info["model"] = tags["com.apple.quicktime.model"]
    return info


def walk_media(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = [x for x in dirs if not x.startswith(".")]
                for f in sorted(files):
                    if not f.startswith(".") and os.path.splitext(f)[1].lower() in VIDEO_EXT | PHOTO_EXT:
                        out.append(os.path.join(root, f))
        elif os.path.exists(p):
            out.append(p)
        else:
            log("skip (not found):", p)
    return out


def probe_many(files, workers=4):
    def one(f):
        try:
            return probe(f)
        except Exception as e:
            log("skip %s: %s" % (f, e))
            return None
    with ThreadPoolExecutor(workers) as ex:
        return [x for x in ex.map(one, files) if x]


def read_index(path):
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]


def write_index(path, rows):
    with open(path, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def parse_ids(spec):
    """'1-40,55' -> {1..40, 55}"""
    want = set()
    for part in (spec or "").split(","):
        part = part.strip()
        if part:
            lo, _, hi = part.partition("-")
            want.update(range(int(lo), int(hi or lo) + 1))
    return want


def hydrate(rows, workers=4):
    """Rows from photos-index carry the library's metadata, not the file's (rotation, HDR, real
    duration). Probe the ones whose file is on this machine; the library fields stay."""
    def one(r):
        if r.get("kind") == "video" and "codec" not in r and r.get("path") and os.path.exists(r["path"]):
            try:
                p = probe(r["path"])
                p.update({k: v for k, v in r.items() if k not in ("w", "h", "dur", "fps", "size")})
                return p
            except Exception as e:
                log("could not probe %s: %s" % (r["path"], e))
        return r
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(one, rows))


def cmd_scan(a):
    rows = probe_many(walk_media(a.paths), a.workers)
    if a.year:
        rows = [r for r in rows if r.get("date", "").startswith(str(a.year))]
    rows.sort(key=lambda r: r.get("date", ""))
    for i, r in enumerate(rows):
        r["id"] = i + 1
    write_index(a.out, rows)
    vids = [r for r in rows if r["kind"] == "video"]
    print("%d items (%d videos, %.1f min; %d photos) -> %s" % (
        len(rows), len(vids), sum(r.get("dur", 0) for r in vids) / 60, len(rows) - len(vids), a.out))


def cmd_probe(a):
    for r in probe_many(walk_media(a.paths)):
        print(json.dumps(r))


# ----------------------------------------------------------------------------
# colour: HDR (HLG / PQ) -> SDR Rec.709, plus one shared grade, baked to 3D LUTs
# ----------------------------------------------------------------------------

def _hlg_inv_oetf(v):
    a, b, c = 0.17883277, 0.28466892, 0.55991073
    v = np.clip(v, 0, 1)
    return np.where(v <= 0.5, v * v / 3.0, (np.exp((v - c) / a) + b) / 12.0)


def _pq_eotf(v):
    m1, m2 = 2610 / 16384, 2523 / 4096 * 128
    c1, c2, c3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
    p = np.power(np.clip(v, 0, 1), 1 / m2)
    return np.power(np.maximum(p - c1, 0) / (c2 - c3 * p), 1 / m1)


def _oetf709(lin):
    lin = np.clip(lin, 0, 1)
    return np.where(lin < 0.018, 4.5 * lin, 1.099 * np.power(lin, 0.45) - 0.099)


def _inv_oetf709(v):
    v = np.clip(v, 0, 1)
    return np.where(v < 0.081, v / 4.5, np.power((v + 0.099) / 1.099, 1 / 0.45))


def _shoulder(x, knee):
    """Identity up to the knee, then a smooth roll-off that never passes 1."""
    return np.where(x <= knee, x, knee + (1 - knee) * (1 - np.exp(-(np.maximum(x, knee) - knee) / (1 - knee))))


def transform_rgb(rgb, kind, look):
    """rgb: (...,3) full-range signal values 0..1. kind: 'hlg', 'pq' or 'sdr'.
    Returns Rec.709 display values 0..1 with the shared grade applied."""
    gain = 2.0 ** float(look.get("ev", 0.0))
    if kind in ("hlg", "pq"):
        # scene light with 1.0 = HDR reference white (75% HLG / 203 nits), then into Rec.709 primaries
        lin = _hlg_inv_oetf(rgb) / 0.265 if kind == "hlg" else _pq_eotf(rgb) * 10000.0 / 203.0
        lin = lin @ M2020_709.T
        y = (lin * LUMA).sum(-1, keepdims=True)
        lo = lin.min(-1, keepdims=True)
        t = np.where(lo < 0, y / np.maximum(y - lo, 1e-9), 1.0)      # pull out-of-gamut colours in, keep luminance
        lin = np.maximum(y + (lin - y) * t, 0) * gain * float(look.get("hdr_exposure", 1.0))
        knee = float(look.get("hdr_knee", 0.5))
    else:
        lin = _inv_oetf709(rgb) * gain
        knee = 0.8
    if kind != "sdr" or gain != 1.0:
        per_channel = _shoulder(lin, knee)
        peak = lin.max(-1, keepdims=True)
        hue_kept = lin * (_shoulder(peak, knee) / np.maximum(peak, 1e-9))
        mix = float(look.get("hdr_mix", 0.5))
        v = _oetf709(mix * per_channel + (1 - mix) * hue_kept)
    else:
        v = np.clip(rgb, 0, 1)
    c = float(look.get("contrast", 0.08))
    if c:
        v = v - c * np.sin(2 * np.pi * v) / (2 * np.pi)                # gentle S-curve, ends pinned
    s = float(look.get("sat", 1.08))
    if s != 1.0:
        y = (v * LUMA).sum(-1, keepdims=True)
        v = y + (v - y) * s
    return np.clip(v, 0, 1)


def lut_file(kind, look, size=65):
    key = hashlib.sha1(json.dumps([kind, size, sorted(look.items())], sort_keys=True).encode()).hexdigest()[:16]
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, "lut_%s_%s.cube" % (kind, key))
    with _LUT_LOCK:
        if not os.path.exists(path):
            g = np.linspace(0, 1, size)
            b, gg, r = np.meshgrid(g, g, g, indexing="ij")           # .cube order: red changes fastest
            out = transform_rgb(np.stack([r, gg, b], -1).reshape(-1, 3), kind, look)
            tmp = "%s.tmp%d" % (path, os.getpid())
            with open(tmp, "w") as fh:
                fh.write("LUT_3D_SIZE %d\n" % size)
                np.savetxt(fh, out, fmt="%.6f")
            os.replace(tmp, path)
    return path


def _esc(path):
    return path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def colour_chain(info, look, w, h, flags="lanczos"):
    """ffmpeg filters: scale to w x h and land in graded 8-bit Rec.709 RGB."""
    kind = info.get("hdr") or "sdr"
    if kind == "sdr":
        matrix = {"bt709": "bt709", "smpte170m": "smpte170m", "bt470bg": "bt470bg",
                  "bt2020nc": "bt2020"}.get(info.get("matrix"), "bt709" if info.get("h", 0) >= 720 or info.get("w", 0) >= 720 else "smpte170m")
    else:
        matrix = "bt2020"
    rng = "pc" if info.get("range") == "pc" else "tv"
    return ["scale=%d:%d:flags=%s+accurate_rnd+full_chroma_int:in_color_matrix=%s:in_range=%s" % (w, h, flags, matrix, rng),
            "format=gbrp10le",
            "lut3d=file='%s':interp=tetrahedral" % _esc(lut_file(kind, look)),
            "format=rgb24"]


# ----------------------------------------------------------------------------
# stills
# ----------------------------------------------------------------------------

def load_photo(path):
    """Open any still as upright sRGB."""
    im = None
    try:
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        im = Image.open(path)
        im.load()
    except Exception:
        tmp = os.path.join(CACHE, "still_%s.jpg" % hashlib.sha1(path.encode()).hexdigest()[:16])
        os.makedirs(CACHE, exist_ok=True)
        if not os.path.exists(tmp):
            if shutil.which("sips"):               # macOS reads HEIC natively
                subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "95", path, "--out", tmp],
                               capture_output=True)
            if not os.path.exists(tmp):
                subprocess.run([FFMPEG, "-v", "error", "-y", "-i", path, "-frames:v", "1", "-q:v", "2", tmp],
                               capture_output=True)
        if not os.path.exists(tmp):
            raise RuntimeError("cannot read still %s (pip install pillow-heif for HEIC)" % path)
        im = Image.open(tmp)
        im.load()
    im = ImageOps.exif_transpose(im)
    icc = im.info.get("icc_profile")
    if icc:
        try:
            from PIL import ImageCms
            import io
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            im = ImageCms.profileToProfile(im.convert("RGB"), src, ImageCms.createProfile("sRGB"), outputMode="RGB")
        except Exception:
            pass
    return im.convert("RGB")


def frame_box(sw, sh, aspect, x=0.5, y=0.5, punch=1.0):
    """Crop box (left, top, w, h) of the given aspect inside a sw x sh frame."""
    if sw / sh > aspect:
        ch, cw = sh, sh * aspect
    else:
        cw, ch = sw, sw / aspect
    cw, ch = cw / punch, ch / punch
    return (sw - cw) * x, (sh - ch) * y, cw, ch


# ----------------------------------------------------------------------------
# beats
# ----------------------------------------------------------------------------

class BeatGrid:
    def __init__(self, beats, bpm=None):
        self.b = np.asarray(beats, float)
        if len(self.b) < 2:
            die("a beat grid needs at least two beats")
        self.bpm = bpm or 60.0 / float(np.median(np.diff(self.b)))

    @classmethod
    def from_bpm(cls, bpm, offset=0.0, n=2048):
        return cls(offset + np.arange(n) * 60.0 / bpm, bpm)

    def time(self, pos):
        b = self.b
        i = int(math.floor(pos))
        if i < 0:
            return float(b[0] + pos * (b[1] - b[0]))
        if i >= len(b) - 1:
            return float(b[-1] + (pos - (len(b) - 1)) * (b[-1] - b[-2]))
        return float(b[i] + (pos - i) * (b[i + 1] - b[i]))

    def pos(self, t):
        b = self.b
        if t <= b[0]:
            return float((t - b[0]) / (b[1] - b[0]))
        if t >= b[-1]:
            return float(len(b) - 1 + (t - b[-1]) / (b[-1] - b[-2]))
        i = int(np.searchsorted(b, t, side="right")) - 1
        return float(i + (t - b[i]) / (b[i + 1] - b[i]))


def decode_audio(path, sr, channels, start=0.0, dur=None, stream=0, tempo=1.0):
    cmd = [FFMPEG, "-v", "error"]
    if start:
        cmd += ["-ss", "%.4f" % start]
    if dur:
        cmd += ["-t", "%.4f" % dur]
    cmd += ["-i", path, "-map", "0:a:%d" % stream, "-vn"]
    if abs(tempo - 1.0) > 1e-3:
        cmd += ["-af", "atempo=%.4f" % tempo]
    cmd += ["-ac", str(channels), "-ar", str(sr), "-f", "f32le", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    x = np.frombuffer(raw, np.float32)
    return x.reshape(-1, channels) if channels > 1 else x


def detect_beats(path, hint=120.0):
    """Tempo and beat times of a steady track. numpy only: spectral-flux onsets,
    autocorrelation tempo, dynamic-programming beat tracker (after Ellis 2007).
    `hint` is the tempo to prefer when half or double time fit equally well."""
    sr, n_fft, hop = 22050, 1024, 128
    x = decode_audio(path, sr, 1)
    if len(x) < sr * 4:
        die("track too short to find a beat: " + path)
    frames = 1 + (len(x) - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(frames)[:, None]
    win = np.hanning(n_fft).astype(np.float32)
    mag = np.empty((frames, n_fft // 2 + 1), np.float32)
    for i in range(0, frames, 2048):                         # in blocks, to keep memory flat
        mag[i:i + 2048] = np.abs(np.fft.rfft(x[idx[i:i + 2048]] * win, axis=1))
    logm = np.log1p(100 * mag)
    flux = np.maximum(logm[1:] - logm[:-1], 0)
    fr = sr / hop
    k = int(fr * 0.5) | 1

    def norm(e):
        e = np.maximum(e - np.convolve(e, np.ones(k) / k, "same"), 0)
        return e / (e.std() + 1e-9)
    low = norm(flux[:, :10].sum(1))                          # below ~200 Hz: the kick, which is where the beat sits
    env = norm(flux.sum(1)) + low
    # tempo: autocorrelation, weighted towards 120 bpm
    lo, hi = int(fr * 60 / 200), int(fr * 60 / 60)
    seg = env[: int(fr * 90)]
    ac = np.correlate(seg, seg, "full")[len(seg) - 1:]
    lags = np.arange(lo, hi)
    prior = np.exp(-0.5 * (np.log2((60 * fr / lags) / float(hint)) / 0.9) ** 2)
    score = ac[lo:hi] * prior
    # a lag is more convincing when its double also lines up
    score = score + 0.5 * np.interp(lags * 2.0, np.arange(len(ac)), ac) * prior
    period = float(lags[int(np.argmax(score))])
    p = int(round(period))
    if lo < p < hi - 1:                                       # parabolic refine
        y0, y1, y2 = ac[p - 1], ac[p], ac[p + 1]
        den = y0 - 2 * y1 + y2
        if den != 0:
            period = p + 0.5 * (y0 - y2) / den
    # dynamic programming
    n = len(env)
    back = np.full(n, -1)
    cum = env.copy()
    tight = 100.0
    a0, a1 = int(round(period / 2)), int(round(period * 2))
    offs = np.arange(-a1, -a0)
    pen = -tight * np.log(-offs / period) ** 2
    for i in range(a1, n):
        cand = cum[i + offs] + pen
        j = int(np.argmax(cand))
        cum[i] = env[i] + cand[j]
        back[i] = i + offs[j]
    i = int(np.argmax(cum[-int(period * 2):])) + n - int(period * 2)
    beats = []
    while i >= 0:
        beats.append(i)
        i = back[i]
    beats = np.array(beats[::-1], int)
    # kick on the beat or on the "and"? Take whichever carries more low end.
    half = int(round(period / 2))
    on = low[np.clip(beats, 0, n - 1)].mean()
    off = low[np.clip(beats + half, 0, n - 1)].mean()
    if off > on * 1.25:
        beats = beats + half
        beats = beats[beats < n]
    # flux frame i compares frames i and i+1. The rise shows before the window centre
    # reaches the hit, so the raw reading runs 13 ms early (measured on synthetic kicks).
    lead = 0.013
    times = ((beats + 1) * hop + n_fft / 2) / sr + lead
    # a steady track is better served by a straight line through the tracked beats
    kk = np.arange(len(times))
    slope, icpt = np.polyfit(kk, times, 1)
    resid = float(np.sqrt(np.mean((times - (slope * kk + icpt)) ** 2)))
    steady = resid < 0.035
    if steady:
        first = int(math.ceil(-icpt / slope)) if icpt < 0 else -int(icpt // slope)
        total = int((len(x) / sr - icpt) / slope)
        times = icpt + slope * np.arange(first, total + 1)
        times = times[times >= 0]
    bpm = 60.0 / (slope if steady else float(np.median(np.diff(times))))
    # which beat of four carries the kick most often: a guess at the bar line
    fi = np.clip((((times - lead) * sr - n_fft / 2) / hop - 1).astype(int), 0, len(low) - 1)
    strength = np.array([low[max(0, j - 3): j + 4].max() for j in fi])
    phase = int(np.argmax([strength[q::4].mean() if len(strength[q::4]) else 0 for q in range(4)]))
    return {"bpm": round(bpm, 3), "steady": bool(steady), "resid_ms": round(resid * 1000, 1),
            "downbeat_phase": phase, "beats": [round(float(t), 4) for t in times]}


def beat_energy(path, times):
    """Loudness of each beat in dB, and the beat where the track lifts the most (a drop or a chorus)."""
    sr = 22050
    x = decode_audio(path, sr, 1)
    edges = np.clip((np.asarray(times) * sr).astype(int), 0, len(x))
    e = np.array([10 * math.log10(float(np.mean(x[i:j] ** 2)) + 1e-10) if j > i else -100.0
                  for i, j in zip(edges[:-1], edges[1:])])
    best, lift = None, 0.0
    for i in range(8, len(e) - 8):
        if times[i] > 90:
            break
        d = float(e[i:i + 8].mean() - e[i - 8:i].mean())
        if d > lift:
            best, lift = i, d
    return [round(float(v), 1) for v in e], (best if lift >= 1.5 else None), round(lift, 1)


def cmd_beats(a):
    if a.audio:
        res = detect_beats(a.audio, a.hint)
        res["source"] = os.path.basename(a.audio)
        res["energy_db"], res["lift_beat"], res["lift_db"] = beat_energy(a.audio, res["beats"])
    else:
        if not a.bpm:
            die("give --audio FILE or --bpm N")
        g = BeatGrid.from_bpm(a.bpm, a.offset, int(a.dur * a.bpm / 60) + 2)
        res = {"bpm": a.bpm, "steady": True, "downbeat_phase": 0, "beats": [round(float(t), 4) for t in g.b]}
    with open(a.out, "w") as fh:
        json.dump(res, fh)
    print("%s bpm, %d beats, %s%s -> %s" % (res["bpm"], len(res["beats"]),
          "steady" if res["steady"] else "tempo drifts (tracked beat by beat)",
          ", bar line guess: beat %d of every 4" % res["downbeat_phase"] if a.audio else "", a.out))
    if a.audio:
        e = res["energy_db"]
        print("loudness per 8 beats (dB), from beat 0: " + " ".join(
            "%.0f" % (sum(e[i:i + 8]) / len(e[i:i + 8])) for i in range(0, min(len(e), 160), 8)))
        if res["lift_beat"] is not None:
            b = res["lift_beat"]
            print("biggest lift: beat %d at %.2fs (+%.1f dB). A reel that starts there opens on the loud part; "
                  "start 8 beats earlier to let a title ride the build." % (b, res["beats"][b], res["lift_db"]))
        else:
            print("no clear lift in the first 90s: the level is even, so any bar line will do as a start")


def cmd_scratch(a):
    """A plain four-on-the-floor loop. It exists so a draft can be watched with a pulse; it is not the soundtrack."""
    bpm, bars = a.bpm, a.bars
    beat = 60.0 / bpm
    n = int(SR * beat * 4 * bars)
    t = np.arange(n) / SR
    rng = np.random.default_rng(7)
    out = np.zeros(n)

    def place(sig, at, gain=1.0):
        i = int(at * SR)
        j = min(n, i + len(sig))
        if i < n:
            out[i:j] += sig[: j - i] * gain

    tk = np.arange(int(SR * 0.35)) / SR
    kick = np.sin(2 * np.pi * (48 * tk + (150 - 48) * 0.035 * (1 - np.exp(-tk / 0.035)))) * np.exp(-tk / 0.11)
    tc = np.arange(int(SR * 0.18)) / SR
    noise = rng.standard_normal(len(tc))
    clap = np.diff(noise, prepend=0) * np.exp(-tc / 0.045)
    th = np.arange(int(SR * 0.05)) / SR
    hat = np.diff(np.diff(rng.standard_normal(len(th)), prepend=0), prepend=0) * np.exp(-th / 0.012)
    roots = [57, 53, 48, 55]                                           # Am F C G
    side = np.ones(n)
    for b in range(bars * 4):
        at = b * beat
        place(kick, at, 0.95)
        i = int(at * SR)
        ln = int(SR * beat * 0.55)
        side[i:i + ln] = np.minimum(side[i:i + ln], np.linspace(0.25, 1, ln)[: max(0, min(ln, n - i))])
        if b % 4 in (1, 3):
            place(clap, at, 0.22)
        place(hat, at + beat / 2, 0.10)
        if b % 2:
            place(hat, at + beat * 0.75, 0.05)
    music = np.zeros(n)
    for bar in range(bars):
        root = roots[bar % 4]
        s0, s1 = int(bar * 4 * beat * SR), min(n, int((bar + 1) * 4 * beat * SR))
        tt = t[s0:s1] - t[s0]
        f0 = 440 * 2 ** ((root - 69 - 12) / 12)
        bass = np.sign(np.sin(2 * np.pi * f0 * tt)) * 0.10 + np.sin(2 * np.pi * f0 * tt) * 0.30
        chord = np.zeros(len(tt))
        for semi in (0, 3 if bar % 4 == 0 else 4, 7, 12):
            f = 440 * 2 ** ((root + semi - 69) / 12)
            chord += np.sin(2 * np.pi * f * tt) + 0.4 * np.sin(2 * np.pi * f * 2.003 * tt)
        gate = (np.sin(2 * np.pi * (tt / beat) * 2) > -0.2) * np.exp(-((tt / (beat / 2)) % 1) * 2.2)
        music[s0:s1] = bass + chord * gate * 0.07
    out += music * side
    lift = np.clip(t / (beat * 8), 0.35, 1.0)                          # two bars of build
    out *= lift
    out = np.tanh(out * 1.3) * 0.8
    with wave.open(a.out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.repeat(out[:, None], 2, 1) * 32767).astype("<i2").tobytes())
    print("placeholder beat: %d bpm, %d bars, %.1fs -> %s" % (bpm, bars, n / SR, a.out))


# ----------------------------------------------------------------------------
# contact sheets and scoring: how shots get chosen
# ----------------------------------------------------------------------------

def _font(size, names=None, index=0):
    cands = list(names or []) + [
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf", "C:/Windows/Fonts/arialbd.ttf"]
    for c in cands:
        try:
            return ImageFont.truetype(c, size, index=index if c in (names or []) else 0)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:                                        # Pillow before 10.1 has only the tiny bitmap font
        return ImageFont.load_default()


def grab_frame(info, t, w, h, look):
    """One graded frame, fitted inside w x h (letterboxed, nothing cropped)."""
    if info["kind"] == "photo":
        im = load_photo(info["path"])
        im.thumbnail((w, h), LANCZOS)
        arr = transform_rgb(np.asarray(im, np.float32) / 255.0, "sdr", look)
        return Image.fromarray((arr * 255 + 0.5).astype(np.uint8))
    sw, sh = info["w"], info["h"]
    k = min(w / sw, h / sh)
    tw, th = max(2, int(sw * k) // 2 * 2), max(2, int(sh * k) // 2 * 2)
    cmd = [FFMPEG, "-v", "error", "-ss", "%.3f" % max(0, t), "-i", info["path"], "-frames:v", "1", "-an",
           "-vf", ",".join(colour_chain(info, look, tw, th, "bicubic")), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    if len(raw) < tw * th * 3:
        return Image.new("RGB", (tw, th), (40, 0, 0))
    return Image.frombuffer("RGB", (tw, th), raw[: tw * th * 3], "raw", "RGB", 0, 1).copy()


def cmd_sheet(a):
    look = {"contrast": 0.0, "sat": 1.0}
    if a.index:
        rows = read_index(a.index)
    else:
        rows = probe_many(walk_media(a.paths), a.workers)
        rows.sort(key=lambda r: r.get("date", ""))
        for i, r in enumerate(rows):
            r["id"] = i + 1
    if a.ids:
        want = parse_ids(a.ids)
        rows = [r for r in rows if r.get("id") in want]
    if a.kind:
        rows = [r for r in rows if r["kind"] == a.kind]
    rows = [r for r in rows if r["kind"] in ("video", "photo")]
    if not a.previews:
        rows = hydrate(rows, a.workers)
    tw, th, n = a.thumb, int(a.thumb * 16 / 9), a.frames
    cells, absent = [], 0                                   # (row, time or None, label)
    for r in rows:
        star = "*" if r.get("favorite") else ""
        have = bool(r.get("path")) and os.path.exists(r["path"])
        prev = r.get("preview") if r.get("preview") and os.path.exists(r["preview"]) else None
        if prev and (a.previews or not have):               # the library's own small copy: one cell, no decoding
            tag = " v%.0fs" % r.get("dur", 0) if r["kind"] == "video" else ""
            cells.append(({"kind": "photo", "path": prev, "name": r.get("name", ""), "date": r.get("date", "")}, None,
                          "#%s%s%s" % (r.get("id", ""), star, tag)))
        elif not have:
            absent += 1
        elif r["kind"] == "photo":
            cells.append((r, None, "#%s%s" % (r.get("id", ""), star)))
        else:
            times = a.times or [r["dur"] * (i + 0.5) / n for i in range(n)]
            for t in times:
                if t < r["dur"]:
                    cells.append((r, t, "#%s%s %.1fs" % (r.get("id", ""), star, t)))
    if absent:
        log("%d item(s) have no file and no preview on this machine (still in iCloud): export them first" % absent)
    if not cells:
        die("nothing to put on a sheet")

    def one(c):
        return grab_frame(c[0], c[1] or 0, tw, th, look)
    with ThreadPoolExecutor(a.workers) as ex:
        thumbs = list(ex.map(one, cells))
    os.makedirs(a.out, exist_ok=True)
    per_page = a.cols * a.rows
    f_small, pad, cap = _font(15), 6, 40
    pages = []
    for p in range(0, len(cells), per_page):
        chunk = list(zip(cells[p:p + per_page], thumbs[p:p + per_page]))
        nrows = (len(chunk) + a.cols - 1) // a.cols
        W, H = a.cols * (tw + pad) + pad, nrows * (th + cap + pad) + pad
        sheet = Image.new("RGB", (W, H), (18, 18, 18))
        d = ImageDraw.Draw(sheet)
        for i, ((r, t, label), im) in enumerate(chunk):
            x, y = pad + (i % a.cols) * (tw + pad), pad + (i // a.cols) * (th + cap + pad)
            sheet.paste(im, (x + (tw - im.width) // 2, y + cap + (th - im.height) // 2))
            d.text((x + 2, y + 1), label, fill=(255, 220, 90), font=f_small)
            sub = "%s %s" % (r.get("date", "")[5:16].replace("T", " "), os.path.splitext(r["name"])[0][-9:])
            if r["kind"] == "video" and t == (a.times or [r["dur"] * 0.5 / n])[0]:
                sub = "%s %.0fs%s" % (r.get("date", "")[5:10], r["dur"], " " + r["hdr"] if r.get("hdr") else "")
            d.text((x + 2, y + 20), sub[:26], fill=(190, 190, 190), font=f_small)
        name = os.path.join(a.out, "sheet_%03d.jpg" % (p // per_page + 1))
        sheet.save(name, quality=85)
        pages.append(name)
    print("%d cells on %d sheet(s) in %s" % (len(cells), len(pages), a.out))
    for name in pages:
        print(name)


def score_clip(info, win=1.0, top=3, afps=12):
    """Rank every `win`-second window of a clip. High = subject moving, camera steady,
    in focus, sensibly exposed. Returns the clip summary and its best windows."""
    sw, sh = info["w"], info["h"]
    k = 128.0 / max(sw, sh)
    w, h = max(16, int(sw * k) // 2 * 2), max(16, int(sh * k) // 2 * 2)
    cmd = [FFMPEG, "-v", "error", "-i", info["path"], "-an", "-vf",
           "fps=%d,scale=%d:%d:flags=bilinear,format=gray" % (afps, w, h), "-f", "rawvideo", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    n = len(raw) // (w * h)
    if n < int(win * afps) + 2:
        return None
    f = np.frombuffer(raw[: n * w * h], np.uint8).reshape(n, h, w).astype(np.float32)
    if info.get("hdr"):
        f = 255.0 * np.clip(f / 255.0 * 1.25, 0, 1)          # HLG sits darker than SDR; rough lift for exposure stats
    # global shift between neighbours by phase correlation, then what still moves after lining them up
    F = np.fft.rfft2(f - f.mean((1, 2), keepdims=True))
    cross = F[1:] * np.conj(F[:-1])
    corr = np.fft.irfft2(cross / (np.abs(cross) + 1e-6), s=(h, w))
    flat = corr.reshape(n - 1, -1).argmax(1)
    dy, dx = flat // w, flat % w
    dy = np.where(dy > h // 2, dy - h, dy)
    dx = np.where(dx > w // 2, dx - w, dx)
    m = max(4, h // 8)
    resid = np.empty(n - 1, np.float32)
    for i in range(n - 1):
        prev = np.roll(f[i], (int(dy[i]), int(dx[i])), (0, 1))
        resid[i] = np.abs(f[i + 1] - prev)[m:-m, m:-m].mean()
    shift = np.hypot(dx / w, dy / h).astype(np.float32)        # camera travel per step, as a share of the frame
    jerk = np.abs(np.diff(shift, prepend=shift[:1]))
    lap = (4 * f[:, 1:-1, 1:-1] - f[:, :-2, 1:-1] - f[:, 2:, 1:-1] - f[:, 1:-1, :-2] - f[:, 1:-1, 2:])
    sharp = lap.var((1, 2))
    mean = f.mean((1, 2))
    clipped = (f > 250).mean((1, 2)) + (f < 6).mean((1, 2))
    L = int(round(win * afps))
    step = max(1, afps // 4)

    def roll(v, length):
        c = np.cumsum(np.insert(v.astype(np.float64), 0, 0))
        return (c[length:] - c[:-length]) / length
    r_res, r_jerk, r_shift = roll(resid, L), roll(jerk, L), roll(shift, L)
    r_sharp, r_mean, r_clip = roll(sharp[1:], L), roll(mean[1:], L), roll(clipped[1:], L)
    act = np.log1p(r_res) / math.log1p(25)                     # subject motion, saturating
    steady = np.clip(1 - r_jerk * 40 - np.maximum(r_shift - 0.02, 0) * 8, 0, 1)
    focus = np.clip(np.log1p(r_sharp) / math.log1p(400), 0, 1)
    expo = np.clip(1 - np.abs(r_mean - 118) / 118, 0, 1) * np.clip(1 - r_clip * 3, 0, 1)
    s = (0.55 * np.clip(act, 0, 1.2) + 0.30 * focus + 0.15) * (0.4 + 0.6 * steady) * (0.4 + 0.6 * expo)
    order = np.argsort(-s[::step]) * step
    picks = []
    for i in order:
        if all(abs(i - j) >= L for j in picks):
            picks.append(int(i))
        if len(picks) >= top:
            break
    wins = [{"t": round(i / afps, 2), "score": round(float(s[i]), 3), "action": round(float(act[i]), 2),
             "steady": round(float(steady[i]), 2), "focus": round(float(focus[i]), 2),
             "expo": round(float(expo[i]), 2)} for i in picks]
    return {"id": info.get("id"), "name": info["name"], "path": info["path"], "dur": round(info["dur"], 2),
            "best": round(float(s.max()), 3), "mean_action": round(float(act.mean()), 2),
            "mean_steady": round(float(steady.mean()), 2), "brightness": round(float(mean.mean()), 1),
            "windows": wins}


def cmd_score(a):
    rows = read_index(a.index) if a.index else probe_many(walk_media(a.paths), a.workers)
    if a.ids:
        want = parse_ids(a.ids)
        rows = [r for r in rows if r.get("id") in want]
    rows = hydrate([r for r in rows if r["kind"] == "video"], a.workers)
    rows = [r for r in rows if r.get("path") and os.path.exists(r["path"]) and r.get("w") and r.get("dur", 0) >= a.win + 0.2]
    if not rows:
        die("no clips to score (are the files on this machine?)")
    with ThreadPoolExecutor(a.workers) as ex:
        res = [x for x in ex.map(lambda r: score_clip(r, a.win, a.top), rows) if x]
    res.sort(key=lambda r: -r["best"])
    if a.out:
        write_index(a.out, res)
    for r in res:
        print("%-5s %-22s %5.1fs best %.2f  %s" % (
            "#%s" % r["id"] if r["id"] else "", r["name"][:22], r["dur"], r["best"],
            "  ".join("%.1fs(%.2f a%.1f s%.1f)" % (w["t"], w["score"], w["action"], w["steady"]) for w in r["windows"])))


# ----------------------------------------------------------------------------
# render
# ----------------------------------------------------------------------------

def _ease(p, kind):
    p = min(1.0, max(0.0, p))
    if kind == "in":
        return p * p
    if kind == "out":
        return 1 - (1 - p) * (1 - p)
    if kind == "inout":
        return p * p * (3 - 2 * p)
    if kind == "expo":
        return 0.0 if p <= 0 else 2 ** (10 * (p - 1))
    return p


def load_grid(edl, base):
    spec = edl.get("beats") or {"bpm": 120}
    if spec.get("file"):
        with open(os.path.join(base, spec["file"])) as fh:
            data = json.load(fh)
        return BeatGrid(data["beats"], data.get("bpm")), float(spec.get("start_beat", 0))
    return BeatGrid.from_bpm(float(spec["bpm"]), float(spec.get("offset", 0.0))), float(spec.get("start_beat", 0))


def build_timeline(edl, grid, start_beat):
    fps = edl["canvas"]["fps"]
    t0 = grid.time(start_beat)
    pos, frame, tl = start_beat, 0, []
    for i, s in enumerate(edl["shots"]):
        if "beats" in s:
            end = pos + float(s["beats"])
        elif "dur" in s:
            end = grid.pos(grid.time(pos) + float(s["dur"]))
        else:
            die("shot %d (%s) needs 'beats' or 'dur'" % (i + 1, s.get("src")))
        f_end = int(round((grid.time(end) - t0) * fps))
        if f_end - frame < 1:
            die("shot %d (%s) is shorter than one frame" % (i + 1, s.get("src")))
        tl.append({"i": i, "shot": s, "f0": frame, "n": f_end - frame, "b0": pos - start_beat, "b1": end - start_beat})
        frame, pos = f_end, end
    return tl, t0


class Overlay:
    """Text burned over the picture ('normal') or used as a window onto it ('window')."""

    def __init__(self, spec, W, H, fps, to_frame, total, scale=1.0):
        """`scale` is canvas-now / canvas-in-the-edit-list, so a half-size draft keeps the same layout."""
        self.s, self.W, self.H = spec, W, H
        f0, f1 = to_frame(spec, total)
        self.f0, self.f1 = f0, f1
        self.fade_in = int(round(float(spec.get("fade_in", 0)) * fps))
        self.fade_out = int(round(float(spec.get("fade_out", 0)) * fps))
        self.mode = spec.get("mode", "normal")
        text = spec["text"]
        names = [spec["font"]] if spec.get("font") else [
            "/System/Library/Fonts/Supplemental/Impact.ttf", "/usr/share/fonts/opentype/inter/InterDisplay-Black.otf",
            "/usr/share/fonts/opentype/inter/Inter-Black.otf", "/System/Library/Fonts/Supplemental/Arial Black.ttf"]
        index = int(spec.get("font_index", 0))
        leading = float(spec.get("leading", 0.1))
        probe_d = ImageDraw.Draw(Image.new("L", (8, 8), 0))

        def width_at(sz):
            b = probe_d.multiline_textbbox((0, 0), text, font=_font(sz, names, index), align="center", spacing=int(sz * leading))
            return max(1, b[2] - b[0])
        if spec.get("fit"):                                      # share of the frame width the text should span
            size = max(8, int(400 * float(spec["fit"]) * W / width_at(400)))
        else:
            size = max(8, int(round(float(spec.get("size", 200)) * scale)))
        self.size = size
        ss = 2 if self.mode == "window" else 1                   # the window mask gets zoomed, so draw it larger
        font = _font(size * ss, names, index)
        mask = Image.new("L", (W * ss, H * ss), 0)
        d = ImageDraw.Draw(mask)
        stroke = int(round(float(spec.get("stroke", 0)) * scale)) * ss
        shadow = int(round(float(spec.get("shadow", 0)) * scale))
        self.spacing = int(size * ss * leading)
        box = d.multiline_textbbox((0, 0), text, font=font, stroke_width=stroke, align="center", spacing=self.spacing)
        cx, cy = float(spec.get("x", 0.5)) * W * ss, float(spec.get("y", 0.5)) * H * ss
        org = (cx - (box[0] + box[2]) / 2, cy - (box[1] + box[3]) / 2)
        self.box = tuple(v / ss for v in (org[0] + box[0], org[1] + box[1], org[0] + box[2], org[1] + box[3]))
        if self.mode == "window":
            d.multiline_text(org, text, font=font, fill=255, align="center", spacing=self.spacing)
            self.mask = mask
            self.bg = Image.new("RGB", (W, H), spec.get("bg", "#FFFFFF"))
            self.zoom = spec.get("zoom")                         # [frames, end_scale]: fly through the letters at the end
            blur = mask.resize((W // 4, H // 4), BILINEAR).filter(ImageFilter.GaussianBlur(max(2, size // 40)))
            arr = np.asarray(blur)
            yy, xx = np.unravel_index(int(arr.argmax()), arr.shape)  # deepest point inside a stroke: aim the zoom there
            self.anchor = ((xx + 0.5) * 4 * ss, (yy + 0.5) * 4 * ss)
        else:
            layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            d2 = ImageDraw.Draw(layer)
            if shadow:
                sh = Image.new("L", (W, H), 0)
                ImageDraw.Draw(sh).multiline_text((org[0], org[1] + shadow), text, font=font, fill=150,
                                                  align="center", spacing=self.spacing, stroke_width=stroke)
                sh = sh.filter(ImageFilter.GaussianBlur(shadow * 2))
                layer.paste((0, 0, 0, 255), (0, 0), sh)
            d2.multiline_text(org, text, font=font, fill=spec.get("fill", "#FFFFFF"), align="center",
                              spacing=self.spacing, stroke_width=stroke, stroke_fill=spec.get("stroke_fill", "#000000"))
            bb = layer.getbbox() or (0, 0, 1, 1)
            self.pos = bb[:2]
            self.rgb = layer.crop(bb).convert("RGB")
            self.alpha = layer.crop(bb).getchannel("A")

    def apply(self, im, f):
        if not (self.f0 <= f < self.f1):
            return im
        k = 1.0
        if self.fade_in and f - self.f0 < self.fade_in:
            k = (f - self.f0 + 1) / (self.fade_in + 1)
        if self.fade_out and self.f1 - f <= self.fade_out:
            k = min(k, (self.f1 - f) / (self.fade_out + 1))
        if self.mode == "window":
            mask = None
            if self.zoom and self.f1 - f <= int(self.zoom[0]):
                p = 1 - (self.f1 - f - 1) / float(self.zoom[0])
                sc = float(self.zoom[1]) ** _ease(p, "in")
                ax, ay = self.anchor
                mw, mh = self.mask.size
                box = (ax - ax / sc, ay - ay / sc, ax + (mw - ax) / sc, ay + (mh - ay) / sc)
                mask = self.mask.resize((self.W, self.H), BILINEAR, box=box)
            if mask is None:
                mask = self.mask.resize((self.W, self.H), LANCZOS) if self.mask.size != (self.W, self.H) else self.mask
                self.mask_small = mask
            out = self.bg.copy()
            out.paste(im, (0, 0), mask)
            return out if k >= 1 else Image.blend(im, out, k)
        a = self.alpha if k >= 1 else self.alpha.point(lambda v: int(v * k))
        im.paste(self.rgb, self.pos, a)
        return im


def shot_frames(ctx, item, look):
    """Yield exactly item['n'] PIL frames for one shot, at the size its move needs."""
    s, n = item["shot"], item["n"]
    W, H, fps = ctx["W"], ctx["H"], ctx["fps"]
    info = ctx["info"][s["src"]]
    z0, z1 = s.get("zoom", ctx["defaults"][info["kind"]].get("zoom", [1.0, 1.0]))
    bump = float(s.get("bump", ctx["defaults"][info["kind"]].get("bump", 0.0)))
    zmax = max(z0, z1) * (1 + bump)
    dw, dh = int(math.ceil(W * zmax / 2) * 2), int(math.ceil(H * zmax / 2) * 2)
    item["dec"] = (dw, dh)
    look = dict(look)
    if s.get("ev"):
        look["ev"] = float(s["ev"])
    x, y, cw, ch = frame_box(info["w"], info["h"], W / H, s.get("x", 0.5), s.get("y", 0.5), float(s.get("punch", 1.0)))
    if info["kind"] == "photo":
        im = load_photo(info["path"]).resize((dw, dh), LANCZOS, box=(x, y, x + cw, y + ch))
        arr = transform_rgb(np.asarray(im, np.float32) / 255.0, "sdr", look)
        im = Image.fromarray((arr * 255 + 0.5).astype(np.uint8))
        for _ in range(n):
            yield im
        return
    freeze = bool(s.get("freeze"))                           # hold one frame of a clip, like a photo
    speed = float(s.get("speed", 1.0))
    need = 0.0 if freeze else n / fps * speed
    t_in = float(s.get("in", 0.0))
    if t_in + need > info["dur"] + 0.02:
        shifted = max(0.0, info["dur"] - need)
        ctx["warn"].append("shot %d %s: in %.2fs + %.2fs runs past the clip end (%.2fs)%s" % (
            item["i"] + 1, s["src"], t_in, need, info["dur"],
            "; moved the in-point to %.2fs" % shifted if need <= info["dur"] else "; the last frame will freeze"))
        t_in = shifted
    item["in"] = t_in
    cwi, chi = int(cw) // 2 * 2, int(ch) // 2 * 2
    vf = ["setpts=(PTS-STARTPTS)/%.6f" % speed, "fps=%s" % fps, "tpad=stop_mode=clone:stop_duration=3",
          "crop=%d:%d:%d:%d" % (cwi, chi, int(round(x)), int(round(y)))] + colour_chain(info, look, dw, dh)
    cmd = [FFMPEG, "-v", "error", "-ss", "%.4f" % t_in, "-t", "%.4f" % (need + 1.0), "-i", info["path"], "-an", "-sn", "-dn",
           "-vf", ",".join(vf), "-frames:v", "1" if freeze else str(n), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=dw * dh * 3)
    size, got, last = dw * dh * 3, 0, None
    try:
        while got < (1 if freeze else n):
            buf = p.stdout.read(size)
            if len(buf) < size:
                break
            last = Image.frombuffer("RGB", (dw, dh), buf, "raw", "RGB", 0, 1)
            got += 1
            yield last
    finally:
        p.stdout.close()
        err = p.stderr.read().decode(errors="replace").strip()
        p.wait()
    if freeze and last is not None:
        for _ in range(n - 1):
            yield last
        return
    if got < n:
        ctx["warn"].append("shot %d %s: ffmpeg gave %d of %d frames%s" % (
            item["i"] + 1, s["src"], got, n, " (%s)" % err[-200:] if err else ""))
        if last is None:
            last = Image.new("RGB", (dw, dh), (0, 0, 0))
        for _ in range(n - got):
            yield last


def move_frame(ctx, item, im, k):
    """Zoom, pan, beat bump and flash for frame k of a shot; returns a canvas-size image."""
    s, n = item["shot"], item["n"]
    W, H = ctx["W"], ctx["H"]
    d = ctx["defaults"][ctx["info"][s["src"]]["kind"]]
    z0, z1 = s.get("zoom", d.get("zoom", [1.0, 1.0]))
    bump = float(s.get("bump", d.get("bump", 0.0)))
    p = k / (n - 1) if n > 1 else 0.0
    z = z0 + (z1 - z0) * _ease(p, s.get("ease", "linear"))
    if bump:
        nb = max(2, int(ctx["fps"] * 0.2))
        z *= 1 + bump * (1 - _ease(min(1.0, k / nb), "out"))
    dw, dh = im.size
    vw, vh = dw / z, dh / z                                       # the visible window, in decoded pixels
    (px0, py0), (px1, py1) = s.get("pan", [[0.5, 0.5], [0.5, 0.5]])
    px, py = px0 + (px1 - px0) * p, py0 + (py1 - py0) * p
    left, top = (dw - vw) * px, (dh - vh) * py
    if abs(vw - W) < 0.01 and abs(vh - H) < 0.01 and left < 0.01 and top < 0.01:
        out = im.copy()
    else:
        out = im.resize((W, H), BICUBIC, box=(left, top, left + vw, top + vh))
    fl = float(s.get("flash", 0.0))
    if fl:
        nf = max(2, int(ctx["fps"] * float(s.get("flash_len", 0.13))))
        if k < nf:
            out = Image.blend(out, ctx["white"], fl * (1 - k / nf) ** 1.5)
    return out


def mix_audio(ctx, edl, tl, t0, total, base, out_wav):
    """Music plus (optionally) each shot's own sound, on one stereo track."""
    fps = ctx["fps"]
    n = int(math.ceil(total / fps * SR))
    master = np.zeros((n, 2), np.float32)
    nat_default = edl.get("nat_gain_db")
    used = False
    for item in tl:
        s = item["shot"]
        info = ctx["info"][s["src"]]
        g = s.get("audio_db", nat_default)
        if g is None or info["kind"] != "video" or info.get("audio") is None or s.get("freeze"):
            continue
        speed = float(s.get("speed", 1.0))
        if not 0.5 <= speed <= 2.0:
            continue
        x = decode_audio(info["path"], SR, 2, item.get("in", float(s.get("in", 0.0))), item["n"] / fps * speed + 0.05,
                         info["audio"], speed)
        ln = min(len(x), int(item["n"] / fps * SR))
        if ln < 200:
            continue
        x = x[:ln] * (10 ** (float(g) / 20))
        fade = min(ln // 2, int(SR * 0.012))
        ramp = np.linspace(0, 1, fade, dtype=np.float32)[:, None]
        x[:fade] *= ramp
        x[-fade:] *= ramp[::-1]
        i0 = int(item["f0"] / fps * SR)
        master[i0:i0 + ln] += x[: max(0, n - i0)]
        used = True
    mus = edl.get("music")
    if mus and mus.get("file"):
        path = os.path.join(base, mus["file"])
        start = float(mus.get("start", t0))
        x = decode_audio(path, SR, 2, max(0.0, start), total / fps + 0.1)
        if start < 0:
            x = np.concatenate([np.zeros((int(-start * SR), 2), np.float32), x])
        x = x[:n] * (10 ** (float(mus.get("gain_db", 0.0)) / 20))
        fo = min(len(x), int(SR * float(mus.get("fade_out", 0.6))))
        if fo:
            x[-fo:] *= np.linspace(1, 0, fo, dtype=np.float32)[:, None] ** 2
        master[: len(x)] += x
        used = True
    with wave.open(out_wav, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        peak = float(np.abs(master).max()) or 1.0
        w.writeframes((master / max(1.0, peak) * 32767).astype("<i2").tobytes())
    return used


def measure_loudness(path):
    r = subprocess.run([FFMPEG, "-hide_banner", "-nostats", "-i", path, "-map", "0:a:0", "-af", "ebur128=peak=true",
                        "-f", "null", "-"], capture_output=True, text=True)
    tail = r.stderr[r.stderr.rfind("Summary:"):]
    i = re.search(r"I:\s*(-?[\d.]+) LUFS", tail)
    pk = re.search(r"Peak:\s*(-?[\d.]+) dBFS", tail)
    return (float(i.group(1)) if i else None), (float(pk.group(1)) if pk else None)


def cmd_render(a):
    with open(a.edl) as fh:
        edl = json.load(fh)
    base = os.path.dirname(os.path.abspath(a.edl))
    root = os.path.join(base, edl.get("media_root", "."))
    cv = edl.setdefault("canvas", {})
    W, H, fps = int(cv.setdefault("w", 1080)), int(cv.setdefault("h", 1920)), int(cv.setdefault("fps", 30))
    if a.draft:
        W, H = W // 2, H // 2
    look = dict(edl.get("look") or {})
    grid, start_beat = load_grid(edl, base)
    tl, t0 = build_timeline(edl, grid, start_beat)
    total = tl[-1]["f0"] + tl[-1]["n"]
    ctx = {"W": W, "H": H, "fps": fps, "warn": [], "info": {}, "white": Image.new("RGB", (W, H), (255, 255, 255)),
           "defaults": {"video": {"zoom": [1.0, 1.0], "bump": 0.0}, "photo": {"zoom": [1.0, 1.08], "bump": 0.0}}}
    for k in ("video", "photo"):
        ctx["defaults"][k].update((edl.get("defaults") or {}).get(k) or {})
    for s in edl["shots"]:
        if s["src"] not in ctx["info"]:
            p = s["src"] if os.path.isabs(s["src"]) else os.path.join(root, s["src"])
            if not os.path.exists(p):
                die("missing source: " + p)
            ctx["info"][s["src"]] = probe(p)

    def to_frame(spec, tot):
        if "beats" in spec:
            f0, f1 = [int(round((grid.time(start_beat + b) - t0) * fps)) for b in spec["beats"]]
        else:
            f0, f1 = [int(round(t * fps)) for t in spec.get("t", [0, tot / fps])]
        return max(0, f0), min(tot, f1)
    overlays = [Overlay(o, W, H, fps, to_frame, total, W / float(cv["w"])) for o in edl.get("overlays") or []]
    for o in overlays:
        if o.box[0] < 0 or o.box[2] > W or o.box[1] < 0 or o.box[3] > H:
            ctx["warn"].append("overlay %r runs off the frame (text box %d..%d of %d wide): lower 'size' or use 'fit'" % (
                o.s["text"], o.box[0], o.box[2], W))
    end = edl.get("end") or {}
    fade_out = int(round(float(end.get("fade_out", 0.0)) * fps))
    black = Image.new("RGB", (W, H), (0, 0, 0))

    tmpdir = tempfile.mkdtemp(prefix="reel-")
    vid, wav = os.path.join(tmpdir, "v.mp4"), os.path.join(tmpdir, "a.wav")
    enc = subprocess.Popen(
        [FFMPEG, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "%dx%d" % (W, H), "-r", str(fps), "-i", "-",
         "-vf", "scale=out_color_matrix=bt709:out_range=tv:flags=accurate_rnd+full_chroma_int,format=yuv420p",
         "-c:v", "libx264", "-preset", "veryfast" if a.draft else "slow", "-crf", "20" if a.draft else str(a.crf),
         "-profile:v", "high", "-g", str(fps), "-bf", "2", "-maxrate", "30M", "-bufsize", "60M",
         "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
         "-movflags", "+faststart", "-an", vid], stdin=subprocess.PIPE)
    f = 0
    for item in tl:
        for k, im in enumerate(shot_frames(ctx, item, look)):
            out = move_frame(ctx, item, im, k)
            for o in overlays:
                out = o.apply(out, f)
            if fade_out and total - f <= fade_out:
                out = Image.blend(black, out, (total - f - 1) / fade_out)
            enc.stdin.write(out.tobytes())
            f += 1
        log("  shot %2d/%d  %-24s %2d fr  beats %.2f-%.2f" % (
            item["i"] + 1, len(tl), item["shot"]["src"][-24:], item["n"], item["b0"], item["b1"]))
    enc.stdin.close()
    if enc.wait() != 0:
        die("encoder failed")
    has_audio = mix_audio(ctx, edl, tl, t0, total, base, wav)
    target = float(edl.get("loudness", -14.0))
    cmd = [FFMPEG, "-v", "error", "-y", "-i", vid]
    if has_audio:
        lufs, _ = measure_loudness(wav)
        gain = 0.0 if lufs is None or lufs < -60 else target - lufs
        cmd += ["-i", wav, "-af", "volume=%.2fdB,alimiter=limit=0.89:level=false" % gain]
    else:
        cmd += ["-f", "lavfi", "-t", "%.4f" % (total / fps), "-i", "anullsrc=r=%d:cl=stereo" % SR]
    cmd += ["-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-ar", str(SR),
            "-t", "%.4f" % (total / fps), "-movflags", "+faststart", a.out]
    subprocess.run(cmd, check=True)
    shutil.rmtree(tmpdir, ignore_errors=True)
    cuts = [{"shot": it["i"] + 1, "src": it["shot"]["src"], "frame": it["f0"], "frames": it["n"],
             "t": round(it["f0"] / fps, 3), "in": round(it.get("in", it["shot"].get("in", 0.0)), 3),
             "still": bool(it["shot"].get("freeze")) or ctx["info"][it["shot"]["src"]]["kind"] == "photo"} for it in tl]
    with open(os.path.splitext(a.out)[0] + ".cuts.json", "w") as fh:
        json.dump({"fps": fps, "frames": total, "music_start": round(t0, 4), "bpm": round(grid.bpm, 3),
                   "fade_out": fade_out, "cuts": cuts}, fh, indent=1)
    print("%s: %d shots, %d frames, %.2fs at %dx%d, %.1f bpm%s" % (
        a.out, len(tl), total, total / fps, W, H, grid.bpm, "" if has_audio else " (silent)"))
    for wmsg in ctx["warn"]:
        print("WARNING " + wmsg)


# ----------------------------------------------------------------------------
# verify
# ----------------------------------------------------------------------------

def cmd_verify(a):
    info = probe(a.file)
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("ok    " if cond else "FAIL  ") + msg)
        ok = ok and cond
    r = json.loads(subprocess.run([FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", "-count_frames", a.file],
                                  capture_output=True, text=True).stdout)
    v = next(s for s in r["streams"] if s["codec_type"] == "video")
    au = [s for s in r["streams"] if s["codec_type"] == "audio"]
    frames = int(v.get("nb_read_frames") or 0)
    check(v["codec_name"] == "h264" and v.get("pix_fmt") == "yuv420p", "video is H.264 yuv420p (%s %s)" % (v["codec_name"], v.get("pix_fmt")))
    check(info["w"] * 16 == info["h"] * 9, "frame is 9:16 (%dx%d)" % (info["w"], info["h"]))
    check(abs(_ratio(v["avg_frame_rate"]) - _ratio(v["r_frame_rate"])) < 0.01, "constant frame rate (%s)" % v["r_frame_rate"])
    check(v.get("color_transfer") == "bt709", "tagged Rec.709 SDR (%s)" % v.get("color_transfer"))
    check(bool(au) and au[0]["codec_name"] == "aac", "has an AAC audio track")
    cuts = None
    side = os.path.splitext(a.file)[0] + ".cuts.json"
    if os.path.exists(side):
        with open(side) as fh:
            cuts = json.load(fh)
        check(frames == cuts["frames"], "frame count matches the edit (%d vs %d)" % (frames, cuts["frames"]))
    if a.edl and cuts:
        with open(a.edl) as fh:
            edl = json.load(fh)
        grid, sb = load_grid(edl, os.path.dirname(os.path.abspath(a.edl)))
        t0 = grid.time(sb)
        worst, at = 0.0, 0
        for c in cuts["cuts"]:
            bp = grid.pos(t0 + c["t"]) - sb
            near = round(bp * 4) / 4
            off = abs((grid.time(sb + near) - t0) - c["t"])
            if off > worst:
                worst, at = off, c["shot"]
        check(worst <= 0.5 / cuts["fps"] + 1e-3, "every cut sits within half a frame of a quarter-beat (worst %.1f ms%s)" % (
            worst * 1000, "" if worst <= 0.5 / cuts["fps"] + 1e-3 else ", the cut into shot %d: a shot timed with 'dur' instead of 'beats'?" % at))
    elif a.edl:
        print("note  no %s next to the file, so cut timing was not checked" % os.path.basename(side))
    # picture: per-frame change, black frames, frozen stretches
    w, h = 54, 96
    raw = subprocess.run([FFMPEG, "-v", "error", "-i", a.file, "-vf", "scale=%d:%d,format=gray" % (w, h), "-f", "rawvideo", "-"],
                         capture_output=True).stdout
    g = np.frombuffer(raw, np.uint8).reshape(-1, h, w).astype(np.float32)
    diff = np.abs(g[1:] - g[:-1]).mean((1, 2))
    fade = int(cuts.get("fade_out", 0)) if cuts else 0
    dark = np.where(g.mean((1, 2)) < 4)[0]
    dark = dark[dark < len(g) - fade]                         # a fade-out the edit asked for may end on black
    check(len(dark) == 0, "no black frames" + ("" if len(dark) == 0 else " (frames %s)" % dark[:8].tolist()))
    if fade:
        print("note  the last %d frames fade to black, as the edit asks (a reel that loops reads better without)" % fade)
    held = set()
    if cuts:
        for c in cuts["cuts"]:
            if c.get("still"):
                held.update(range(c["frame"], c["frame"] + c["frames"]))
    still, run = [], 0
    for i, dv in enumerate(diff):
        run = run + 1 if dv < 0.05 else 0
        if run == int(info["fps"] * 0.4):
            still.append(i - run + 1)
    meant = [f for f in still if f in held]
    still = [f for f in still if f not in held]
    check(not still, "no frozen stretch of 0.4s or more" + ("" if not still else " (from frames %s)" % still[:6]))
    if meant:
        print("note  a still is held without any move from frame(s) %s: give it a zoom if that was not meant" % meant[:6])
    if cuts:
        soft = [c["shot"] for c in cuts["cuts"][1:] if diff[c["frame"] - 1] < 3.0]
        print("note  %d of %d cuts change the picture clearly%s" % (
            len(cuts["cuts"]) - 1 - len(soft), len(cuts["cuts"]) - 1,
            "" if not soft else "; look at the cut into shot(s) %s (similar frames either side)" % soft[:12]))
    if au:
        lufs, peak = measure_loudness(a.file)
        if lufs is not None and lufs > -60:
            check(-16.5 <= lufs <= -12.0, "loudness %.1f LUFS (target -14)" % lufs)
            check(peak is not None and peak <= -0.5, "true peak %.1f dBFS" % (peak if peak is not None else 0))
            if cuts and len(cuts["cuts"]) > 4 and info["dur"] >= 6:
                # nobody in this loop can hear: find the beat in the finished file and see where the cuts fall against it
                try:
                    heard = BeatGrid(detect_beats(a.file, float(cuts.get("bpm") or 120))["beats"])
                    offs = []
                    for c in cuts["cuts"][1:]:
                        pos = heard.pos(c["t"])
                        offs.append(c["t"] - heard.time(round(pos * 2) / 2))
                    med = float(np.median(offs)) * 1000
                    print(("note  " if abs(med) <= 40 else "warn  ") + "cuts against the beat heard in the file: median %+.0f ms%s" % (
                        med, "" if abs(med) <= 40 else " (more than a frame out: check music.start, or the track's beat is hard to read)"))
                except (SystemExit, Exception):
                    print("note  could not find a beat in the file's audio to compare the cuts with")
        else:
            print("note  the audio track is silent")
    print("%.2fs, %d frames, %.1f MB" % (info["dur"], frames, info["size"] / 1e6))
    print("ALL CHECKS PASSED" if ok else "CHECKS FAILED")
    sys.exit(0 if ok else 1)


def cmd_storyboard(a):
    """One numbered frame per shot of a rendered reel, on a single image:
    the thing to point at when asking for a swap ("lose 12, more like 30")."""
    side = os.path.splitext(a.file)[0] + ".cuts.json"
    if not os.path.exists(side):
        die("no %s next to the file (render writes it)" % os.path.basename(side))
    with open(side) as fh:
        cuts = json.load(fh)
    info = probe(a.file)
    look = {"contrast": 0.0, "sat": 1.0}
    tw, th, fps = a.thumb, int(a.thumb * info["h"] / info["w"]), cuts["fps"]
    with ThreadPoolExecutor(a.workers) as ex:
        thumbs = list(ex.map(lambda c: grab_frame(info, (c["frame"] + c["frames"] // 2) / fps, tw, th, look), cuts["cuts"]))
    n, pad, cap = len(thumbs), 8, 34
    rows = (n + a.cols - 1) // a.cols
    sheet = Image.new("RGB", (a.cols * (tw + pad) + pad, rows * (th + cap + pad) + pad), (18, 18, 18))
    d = ImageDraw.Draw(sheet)
    big, small = _font(26), _font(15)
    for i, (c, im) in enumerate(zip(cuts["cuts"], thumbs)):
        x, y = pad + (i % a.cols) * (tw + pad), pad + (i // a.cols) * (th + cap + pad)
        sheet.paste(im, (x + (tw - im.width) // 2, y + cap))
        d.text((x + 2, y + 2), str(c["shot"]), fill=(255, 220, 90), font=big)
        d.text((x + 50, y + 12), "%.1fs" % c["t"], fill=(190, 190, 190), font=small)
    sheet.save(a.out, quality=88)
    print("%d shots -> %s (%dx%d)" % (n, a.out, sheet.width, sheet.height))


# ----------------------------------------------------------------------------
# Apple Photos library (macOS)
# ----------------------------------------------------------------------------

def cmd_photos_index(a):
    """Index a year of an Apple Photos library without exporting anything.
    Reads only the library database; originals still in iCloud are listed with missing=true."""
    try:
        import osxphotos
    except ImportError:
        die("pip install osxphotos (and give this terminal Full Disk Access in System Settings > Privacy & Security)")
    db = osxphotos.PhotosDB(dbfile=a.library) if a.library else osxphotos.PhotosDB()
    photos = db.photos(from_date=datetime(a.year, 1, 1), to_date=datetime(a.year + 1, 1, 1), movies=True, images=True)
    rows = []

    def get(obj, name, default=None):
        try:
            v = getattr(obj, name)
            return default if v is None else v
        except Exception:
            return default
    for p in photos:
        if get(p, "hidden", False) or get(p, "intrash", False) or get(p, "shared", False):
            continue
        if get(p, "syndicated", False) and not get(p, "saved_to_library", True):
            continue                                         # "Shared with You" items that were never saved
        if get(p, "burst", False) and not get(p, "burst_selected", True) and not get(p, "burst_key", False):
            continue
        movie = bool(get(p, "ismovie", False))
        place = get(p, "place")
        score = get(p, "score")
        loc = get(p, "location", (None, None)) or (None, None)
        derivs = get(p, "path_derivatives", []) or []
        search = get(p, "search_info")
        row = {
            "uuid": p.uuid, "name": get(p, "original_filename", ""), "kind": "video" if movie else "photo",
            "date": p.date.strftime("%Y-%m-%dT%H:%M:%S") if get(p, "date") else "",
            "w": get(p, "width", 0), "h": get(p, "height", 0),
            "favorite": bool(get(p, "favorite", False)), "selfie": bool(get(p, "selfie", False)),
            "screenshot": bool(get(p, "screenshot", False)), "screen_recording": bool(get(p, "screen_recording", False)),
            "live": bool(get(p, "live_photo", False)), "slow_mo": bool(get(p, "slow_mo", False)),
            "time_lapse": bool(get(p, "time_lapse", False)), "edited": bool(get(p, "hasadjustments", False)),
            "persons": [x for x in (get(p, "persons", []) or []) if x and not x.startswith("_")],
            "labels": list(get(p, "labels", []) or []), "albums": list(get(p, "albums", []) or []),
            "keywords": list(get(p, "keywords", []) or []),
            "place": get(place, "name", "") if place else "",
            "lat": round(loc[0], 5) if loc[0] is not None else None, "lon": round(loc[1], 5) if loc[1] is not None else None,
            "missing": bool(get(p, "ismissing", False)), "path": get(p, "path", "") or "",
            "edited_path": get(p, "path_edited", "") or "",
            # the library's own small copies: there even when the original is still in iCloud
            "preview": next((d for d in derivs if os.path.splitext(d)[1].lower() in PHOTO_EXT), ""),
            "preview_video": next((d for d in derivs if os.path.splitext(d)[1].lower() in VIDEO_EXT), ""),
        }
        if not movie and row["live"]:
            row["live_path"] = get(p, "path_live_photo", "") or ""   # the 3 seconds of motion behind a Live Photo
        ex = get(p, "exif_info")
        row["camera"] = " ".join(x for x in (get(ex, "camera_make", "") or "", get(ex, "camera_model", "") or "") if x) if ex else ""
        row["lens"] = (get(ex, "lens_model", "") or "") if ex else ""
        row["app"] = (get(p, "imported_by", (None, None)) or (None, None))[1] or ""   # the app that saved it, if not the camera
        if movie:
            row["dur"] = round(float(get(p, "duration", 0) or (get(ex, "duration", 0) if ex else 0) or 0), 2)
            row["fps"] = round(float(get(ex, "fps", 0) or 0), 2) if ex else 0.0
        if score:
            row["score"] = {k: round(float(get(score, k, 0) or 0), 3) for k in (
                "overall", "curation", "highlight_visibility", "interesting_subject", "well_framed_subject",
                "well_timed_shot", "pleasant_lighting", "sharply_focused_subject", "failure")}
        if search:
            row["activities"] = list(get(search, "activities", []) or [])
            row["venues"] = list(get(search, "venue_types", []) or [])
        rows.append(row)
    rows.sort(key=lambda r: r["date"])
    for i, r in enumerate(rows):
        r["id"] = i + 1
    write_index(a.out, rows)
    vids = [r for r in rows if r["kind"] == "video"]
    print("%d items in %d (%d videos, %.0f min; %d photos; %d favourites; %d originals not on this Mac) -> %s" % (
        len(rows), a.year, len(vids), sum(r.get("dur", 0) for r in vids) / 60, len(rows) - len(vids),
        sum(r["favorite"] for r in rows), sum(r["missing"] for r in rows), a.out))
    index_summary(rows)


def index_summary(rows):
    """The words this library uses, so the shortlist can be asked for the right ones."""
    def top(key, n):
        c = {}
        for r in rows:
            v = r.get(key)
            for x in (v if isinstance(v, list) else [v] if v else []):
                c[x] = c.get(x, 0) + 1
        return ", ".join("%s (%d)" % kv for kv in sorted(c.items(), key=lambda kv: -kv[1])[:n])
    for title, key, n in (("people", "persons", 12), ("labels", "labels", 40), ("activities", "activities", 15),
                          ("venues", "venues", 15), ("places", "place", 15), ("albums", "albums", 15), ("saved by", "app", 8)):
        t = top(key, n)
        if t:
            print("  %-10s %s" % (title, t))
    by_month = {}
    for r in rows:
        by_month.setdefault(r.get("date", "")[:7], [0, 0])[r["kind"] == "video"] += 1
    print("  by month   " + "  ".join("%s %dp/%dv" % (m[5:], v[0], v[1]) for m, v in sorted(by_month.items())))


AVOID_LABELS = "screenshot,document,receipt,handwriting,whiteboard,diagram,qr code,meme,invoice,chart,map,text"


def cmd_shortlist(a):
    """Cut a year of library rows down to the ones worth looking at, spread across the year.
    It ranks on what the library already knows; the choosing is still done by eye, on sheets."""
    rows = read_index(a.index)
    want = [w.strip().lower() for w in (a.want or "").split(",") if w.strip()]
    avoid = set(w.strip().lower() for w in (a.avoid if a.avoid is not None else AVOID_LABELS).split(",") if w.strip())
    people = [x.strip().lower() for x in (a.person or [])]
    dropped, cand = {}, []
    vids = [r for r in rows if r.get("kind") == "video"]
    camera_known = sum(1 for r in vids if r.get("camera")) >= 0.3 * max(1, len(vids))   # only trust the field if it is filled in

    def drop(why):
        dropped[why] = dropped.get(why, 0) + 1
    for r in rows:
        labels = [str(x).lower() for x in (r.get("labels") or [])]
        if r.get("screenshot") or r.get("screen_recording"):
            drop("screenshot or screen recording")
            continue
        if avoid.intersection(labels):
            drop("label on the avoid list")
            continue
        video = r.get("kind") == "video"
        dur = float(r.get("dur") or 0)
        if a.videos_only and not video and not r.get("live"):
            drop("still photo (--videos-only)")
            continue
        if video and dur and dur < a.min_dur:
            drop("clip under %.1fs" % a.min_dur)
            continue
        if video and dur > a.max_dur:
            drop("clip over %.0fs" % a.max_dur)
            continue
        if video and camera_known and not r.get("camera") and not a.keep_exports:
            drop("video with no camera data (an export, a download or a screen capture)")
            continue
        hay = " | ".join(labels + [str(x).lower() for k in ("activities", "venues", "albums", "keywords")
                                   for x in (r.get(k) or [])] + [str(r.get("place") or "").lower()])
        hits = [w for w in want if w in hay]
        persons = [x.lower() for x in (r.get("persons") or [])]
        sc = r.get("score") or {}
        pts = float(sc.get("overall", 0.3))
        pts += 0.5 if r.get("favorite") else 0.0
        pts += 0.3 if people and any(x in persons for x in people) else 0.1 if persons else 0.0
        pts += min(0.45, 0.15 * len(hits))
        pts += 0.25 if video else 0.1 if r.get("live") else 0.0
        pts += 0.1 if r.get("edited") else 0.0
        if video and dur > 20 and (r.get("selfie") or "front" in str(r.get("lens") or "").lower()):
            pts -= 0.4                                       # long front-camera takes are mostly talking to camera
        r = dict(r, pick=round(pts, 3), hits=hits)
        cand.append(r)
    cand.sort(key=lambda r: -r["pick"])
    per_day, per_month, kept = {}, {}, []
    for r in cand:
        day, month = r.get("date", "")[:10], r.get("date", "")[:7]
        if per_day.get(day, 0) >= a.per_day or per_month.get(month, 0) >= a.per_month:
            continue
        per_day[day] = per_day.get(day, 0) + 1
        per_month[month] = per_month.get(month, 0) + 1
        kept.append(r)
    kept.sort(key=lambda r: r.get("date", ""))
    write_index(a.out, kept)
    print("%d of %d kept -> %s" % (len(kept), len(rows), a.out))
    for why, n in sorted(dropped.items(), key=lambda kv: -kv[1]):
        print("  dropped %5d  %s" % (n, why))
    print("  month     in library  kept  (videos)  days")
    months = sorted(set(r.get("date", "")[:7] for r in rows))
    for m in months:
        k = [r for r in kept if r.get("date", "").startswith(m)]
        print("  %s  %9d  %4d  %8d  %4d" % (m, sum(1 for r in rows if r.get("date", "").startswith(m)), len(k),
                                           sum(1 for r in k if r["kind"] == "video"), len(set(r["date"][:10] for r in k))))
    if want:
        for w in want:
            print("  '%s' matched %d kept item(s)" % (w, sum(1 for r in kept if w in r["hits"])))


def cmd_uuids(a):
    rows = read_index(a.index)
    want = parse_ids(a.ids)
    got = [r["uuid"] for r in rows if r.get("id") in want and r.get("uuid")]
    with open(a.out, "w") as fh:
        fh.write("\n".join(got) + "\n")
    print("%d uuid(s) -> %s" % (len(got), a.out))


def colour_selftest():
    """Known colours through this machine's ffmpeg and back. Proves the HDR->SDR and the SDR
    path end to end (matrix, range, LUT order), which is the part that differs between ffmpeg builds."""
    tmp = tempfile.mkdtemp(prefix="reel-selftest-")
    W, H, n = 640, 360, 8
    patches = np.array([[0.75, 0.75, 0.75], [0.50, 0.50, 0.50], [0.25, 0.25, 0.25], [0.92, 0.92, 0.92],
                        [0.70, 0.50, 0.40], [0.35, 0.52, 0.74], [0.36, 0.58, 0.30], [0.78, 0.30, 0.26]])
    out = []
    try:
        for kind, kr, kb, tags in (("hlg", 0.2627, 0.0593, ("bt2020", "arib-std-b67", "bt2020nc")),
                                   ("sdr", 0.2126, 0.0722, ("bt709", "bt709", "bt709"))):
            y = patches @ np.array([kr, 1 - kr - kb, kb])
            cb = (patches[:, 2] - y) / (2 * (1 - kb))
            cr = (patches[:, 0] - y) / (2 * (1 - kr))
            bw = W // n
            planes = (np.repeat(np.round(64 + 876 * y), bw), np.repeat(np.round(512 + 896 * cb), bw // 2),
                      np.repeat(np.round(512 + 896 * cr), bw // 2))
            frame = b"".join(np.tile(pl.astype("<u2"), (H, 1)).tobytes() for pl in planes)
            raw, mov = os.path.join(tmp, kind + ".yuv"), os.path.join(tmp, kind + ".mov")
            with open(raw, "wb") as fh:
                fh.write(frame * 6)
            r = subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv422p10le", "-s", "%dx%d" % (W, H),
                                "-r", "30", "-i", raw, "-c:v", "prores_ks", "-profile:v", "3", "-color_primaries", tags[0],
                                "-color_trc", tags[1], "-colorspace", tags[2], "-color_range", "tv", mov],
                               capture_output=True, text=True)
            if r.returncode != 0 or not os.path.exists(mov):
                out.append((kind, None, "could not write a test clip (%s)" % r.stderr.strip()[-120:]))
                continue
            info = probe(mov)
            if (info.get("hdr") or "sdr") != kind:
                out.append((kind, None, "the test clip's colour tags did not survive (read back as %s)" % (info.get("hdr") or "sdr")))
                continue
            im = np.asarray(grab_frame(info, 0.0, W, H, {}), np.float32)
            got = np.array([im[H // 4: 3 * H // 4, i * bw + bw // 4: i * bw + 3 * bw // 4].mean((0, 1)) for i in range(n)])
            out.append((kind, float(np.abs(got - transform_rgb(patches, kind, {}) * 255).max()), ""))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out


def cmd_doctor(a):
    ok = True
    for tool in (FFMPEG, FFPROBE):
        path = shutil.which(tool)
        print(("ok    " if path else "FAIL  ") + "%s %s" % (tool, path or "not found (brew install ffmpeg)"))
        ok = ok and bool(path)
    if shutil.which(FFMPEG):
        ver = subprocess.run([FFMPEG, "-version"], capture_output=True, text=True).stdout.splitlines()[0]
        print("      " + ver)
        filters = subprocess.run([FFMPEG, "-hide_banner", "-filters"], capture_output=True, text=True).stdout
        encs = subprocess.run([FFMPEG, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
        for name, hay in (("lut3d", filters), ("tpad", filters), ("ebur128", filters), ("alimiter", filters),
                          ("libx264", encs), ("aac", encs)):
            has = re.search(r"\b%s\b" % name, hay) is not None
            print(("ok    " if has else "FAIL  ") + "ffmpeg has " + name)
            ok = ok and has
    print("ok    python %s, numpy %s, Pillow %s" % (sys.version.split()[0], np.__version__, Image.__version__))
    for mod, why in (("pillow_heif", "HEIC photos (not needed on a Mac: sips is used)"), ("osxphotos", "Apple Photos library")):
        try:
            __import__(mod)
            print("ok    %s" % mod)
        except ImportError:
            print("note  %s not installed: %s" % (mod, why))
    if ok:
        for kind, err, why in colour_selftest():
            name = "iPhone HDR (HLG) -> SDR" if kind == "hlg" else "SDR"
            good = err is not None and err <= 4.0
            print(("ok    " if good else "FAIL  ") + "colour path, %s: %s" % (
                name, why or "worst patch off by %.1f of 255" % err))
            ok = ok and good
    sys.exit(0 if ok else 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("doctor")
    p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser("probe")
    p.add_argument("paths", nargs="+")
    p.set_defaults(fn=cmd_probe)
    p = sub.add_parser("scan")
    p.add_argument("paths", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--year", type=int)
    p.add_argument("--workers", type=int, default=4)
    p.set_defaults(fn=cmd_scan)
    p = sub.add_parser("photos-index")
    p.add_argument("--out", required=True)
    p.add_argument("--year", type=int, required=True)
    p.add_argument("--library")
    p.set_defaults(fn=cmd_photos_index)
    p = sub.add_parser("shortlist")
    p.add_argument("--index", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--want", help="comma list of words to favour in labels, places, albums, e.g. hike,pool,beach")
    p.add_argument("--avoid", help="comma list of labels to drop (default: %s)" % AVOID_LABELS)
    p.add_argument("--person", action="append", help="a name from the People album to favour; repeat for more")
    p.add_argument("--per-month", type=int, default=80)
    p.add_argument("--per-day", type=int, default=12)
    p.add_argument("--min-dur", type=float, default=1.5)
    p.add_argument("--max-dur", type=float, default=240.0)
    p.add_argument("--videos-only", action="store_true", help="keep clips and Live Photos, drop plain stills")
    p.add_argument("--keep-exports", action="store_true", help="keep videos that carry no camera data (edited exports, downloads)")
    p.set_defaults(fn=cmd_shortlist)
    p = sub.add_parser("uuids")
    p.add_argument("--index", required=True)
    p.add_argument("--ids", required=True)
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_uuids)
    p = sub.add_parser("sheet")
    p.add_argument("paths", nargs="*")
    p.add_argument("--index")
    p.add_argument("--ids", help="e.g. 1-40,55")
    p.add_argument("--kind", choices=["video", "photo"])
    p.add_argument("--out", required=True)
    p.add_argument("--frames", type=int, default=4, help="frames per clip")
    p.add_argument("--times", type=float, nargs="*", help="exact times instead of evenly spread frames")
    p.add_argument("--previews", action="store_true",
                   help="use the Photos library's own small copies: one cell per item, fast, works for originals still in iCloud")
    p.add_argument("--thumb", type=int, default=180, help="thumbnail width")
    p.add_argument("--cols", type=int, default=8)
    p.add_argument("--rows", type=int, default=4)
    p.add_argument("--workers", type=int, default=4)
    p.set_defaults(fn=cmd_sheet)
    p = sub.add_parser("score")
    p.add_argument("paths", nargs="*")
    p.add_argument("--index")
    p.add_argument("--out")
    p.add_argument("--ids", help="e.g. 1-40,55")
    p.add_argument("--win", type=float, default=1.0)
    p.add_argument("--top", type=int, default=3)
    p.add_argument("--workers", type=int, default=4)
    p.set_defaults(fn=cmd_score)
    p = sub.add_parser("beats")
    p.add_argument("--audio")
    p.add_argument("--bpm", type=float)
    p.add_argument("--hint", type=float, default=120.0, help="with --audio: the tempo to prefer between half and double time")
    p.add_argument("--offset", type=float, default=0.0)
    p.add_argument("--dur", type=float, default=180.0)
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_beats)
    p = sub.add_parser("scratch")
    p.add_argument("--bpm", type=float, default=122)
    p.add_argument("--bars", type=int, default=24)
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_scratch)
    p = sub.add_parser("render")
    p.add_argument("edl")
    p.add_argument("--out", required=True)
    p.add_argument("--draft", action="store_true", help="half size, fast encode")
    p.add_argument("--crf", type=int, default=18)
    p.set_defaults(fn=cmd_render)
    p = sub.add_parser("storyboard")
    p.add_argument("file")
    p.add_argument("--out", required=True)
    p.add_argument("--thumb", type=int, default=200)
    p.add_argument("--cols", type=int, default=8)
    p.add_argument("--workers", type=int, default=4)
    p.set_defaults(fn=cmd_storyboard)
    p = sub.add_parser("verify")
    p.add_argument("file")
    p.add_argument("--edl")
    p.set_defaults(fn=cmd_verify)
    a = ap.parse_args()
    try:
        a.fn(a)
    except BrokenPipeError:                                  # output piped into head, say
        sys.stderr.close()


if __name__ == "__main__":
    main()
