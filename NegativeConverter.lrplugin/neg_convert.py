#!/usr/bin/env python3
"""
neg_convert.py - camera-scanned colour negative -> positive (Coolscan-ish look)

  python neg_convert.py scan1.tif
  python neg_convert.py scan1.tif scan2.tif        (several files)
  python neg_convert.py *.tif                      (wildcards work on Windows too)

Pipeline
  1. white balance on the perforations (bare light source)
  2. divide by film base (removes the orange mask)
  3. automatic frame detection (24 x 36 mm, placed between the two perforation rows from
     the film's own measures; the density edges decide the exact position)
  4. blue-channel reconstruction where the scan has lost it (dense areas of the negative), one
     film model per roll - see "Blue repair" below
  5. density-domain inversion, per-channel levels measured inside the frame
  6. automatic exposure (dark frames are lifted, never darkened), smooth highlight roll-off,
     gentle S-curve, sRGB encode

Outputs (next to the input file, or in --outdir):
  <name>_positive_crop.jpg        frame only
  <name>_positive_full.jpg        whole scan incl. rebate / perforations
  <name>_positive_crop_16bit.tif  frame only, 16 bit (only for 16-bit input)

Assumes: perforations run along the top and bottom of the image,
input is gamma-encoded (normal TIFF/JPEG export), sRGB by default. A TIFF that carries another RGB profile
(ProPhoto, Adobe RGB, Display P3, a linear one ...) is recognised from the profile and converted (--input forces
a space). 16-bit integer and 32-bit float TIFFs are read (float = linear light, e.g. darktable's "TIFF 32 bit float"
with a linear output profile: no clipping of negative values, the best input). Camera RAW files (CR3, NEF, ARW, DNG
...) are read directly: with rawpy (pip install rawpy) if it loads, otherwise through darktable-cli (a temporary 16-bit
linear TIFF that is deleted afterwards) - linear data, no colour conversion before the density maths. The result is
always written as sRGB.

Blue repair (on by default, --no-fix-blue to disable): seen through the orange mask, a dense negative lets
almost no blue light through, and camera-developed TIFFs/JPEGs have that blue clipped to exactly 0 (often in
half the frame or more: sky, sunlit surfaces). Read as density that is "infinitely dense" and the positive
turns blue. The blue there is reconstructed from green/red with a censored regression ("blue is at least
this dense, and follows green along the film's neutral axis"); all frames of one film are fitted together
(two passes: a quick analysis of every file first). It is a reconstruction, not a measurement. For true
colour the scan has to keep the blue: expose the scan brighter (the blue channel needs ~2-3 stops more than
the film base suggests - bracket if red/green clip), develop the RAW with a wide gamut (ProPhoto) and no black
clipping: in sRGB the camera's colour conversion alone turns much of that blue negative, i.e. clips it to 0.
Colour balance of reconstructed frames can be nudged with --blue / --tint.

Safety: a file is never saved as a black placeholder. If the perforations cannot be measured the
white balance of the previous good frame of the same run is borrowed (and flagged); if there is
none, or the frame has no usable tonal range, the file is reported as FAILED and nothing is written.
The summary at the end lists every file that needs a look. Files named *_positive_* / *_check.jpg
are recognised as outputs and skipped, so `*.tif` can be re-run in the same folder.
"""
import argparse
import contextlib
import struct
import glob
import gc
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import numpy as np
import cv2

# ---- look parameters (also available as command-line options) ----
GAMMA_NEG = 0.85      # colour-negative gamma; lower = more contrast
LOW_PCT, HIGH_PCT = 0.5, 99.7
S_CURVE = 0.12        # 0 = none
SAT = 1.0
HILITE = 0.0       # highlights pulled down (negative) / lifted (positive): o += HILITE*o^2 after the S-curve
TONE = None        # extra tone / colour-balance controls (dict, see tone_shape); None = off
CROP_INSET = 20       # px trimmed inside the detected frame edge
DEV_THRESHOLD = 0.08  # (no longer used by the frame detection; kept so that --threshold is still accepted)
MIN_HOLES = 6         # fewer perforations than this -> white balance is not trusted
MIN_SPAN = 0.05       # density range inside the frame below this = blank / unusable frame
FIX_BLUE = True       # reconstruct the blue channel where it was lost (dense areas of the negative)
BLUE_CLIP = 0.038     # blue below this fraction of full scale counts as lost (2500 of 65535)
BLUE_FULL = 0.076     # ... and is fully trusted above this one
BLUE_NOISE = 0.0107   # typical noise of a dark blue value, as a fraction of full scale
BLUE_MIN_FRAC = 0.01  # repair a frame when more than this part of it has lost its blue
KAPPA_PRIOR = 1.8     # typical blue/green density slope of colour negative film
KAPPA_RANGE = (1.1, 2.6)
AUTO_EXPOSURE = True  # lift dark frames so the median lands near mid-grey (never darkens)
TARGET_MID = 0.14     # target median luminance (scene-linear)
EXPOSURE = 0.0        # extra exposure in stops
BLUE_SHIFT = 0.0      # colour shift in stops of blue (+ = bluer / cooler)
TINT = 0.0            # colour shift in stops of green (+ = greener, - = more magenta)
LAST_LIGHT = None     # (perf colour, film base, perforations) of the last good frame of this run
LAST_LIGHT_CS = None  # colour space that LAST_LIGHT was measured in
INPUT_SPACE = "auto"   # "auto" = read the TIFF's ICC profile | "srgb" | "prophoto"
CS = None             # colour space of the file being processed (set by _light_and_density)
RAW_BACKEND = "auto"  # camera RAW decoder: "auto" = rawpy if it loads, else darktable-cli | "rawpy" | "darktable"
DARKTABLE_CLI = ""    # path of darktable-cli (or of the darktable folder); empty = look for it
_NOTED = set()        # notices that are printed once per run
NOISE_LIN = None      # linear inputs: noise of the darkest blue, as a fraction of full scale (measured per file)
LAST_STATS = {}       # facts about the file process() converted last
ROLL = {}             # abspath -> blue model of that file's film (filled by prepare_roll)


# ------------------------------------------------------------------ io
def read_image(path):
    """cv2.imread fails on non-ASCII (e.g. Korean) paths on Windows; decode from bytes instead."""
    data = np.fromfile(path, dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_UNCHANGED)
    if img is None:
        raise IOError(f"cannot read image: {path}")
    if img.ndim == 2:
        raise ValueError("grayscale image: a colour scan is required")
    img = img[..., :3]
    if img.dtype.kind == "f":                       # 32-bit float TIFF: may hold negative / >1 values, never NaN
        img = np.nan_to_num(img.astype(np.float32, copy=False), nan=0.0, posinf=1e4, neginf=-1e4)
    return img


def write_image(path, arr, quality=95):
    ext = os.path.splitext(path)[1].lower()
    params = [cv2.IMWRITE_JPEG_QUALITY, quality] if ext in (".jpg", ".jpeg") else []
    ok, buf = cv2.imencode(ext, arr, params)
    if not ok:
        raise IOError(f"cannot encode {path}")
    buf.tofile(path)


# ------------------------------------------------------------- colour
def srgb_to_lin(x):
    return np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)


def lin_to_srgb(x):
    x = np.clip(x, 0, 1)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * x ** (1 / 2.4) - 0.055)


# ------------------------------------------------------------ tone shaping (the Edit controls of the Lightroom panel)
TONE_DEFAULTS = dict(bright=0.0, lights=0.0, darks=0.0, whites=0.0, blacks=0.0, fade=0.0,      # -100..100
                     softhi=0.0, softlo=0.0,                                                    # 0 / 1
                     md=(0.0, 0.0, 0.0), hi=(0.0, 0.0, 0.0), sh=(0.0, 0.0, 0.0),               # colour balance R, G, B  -100..100
                     hirange=5.0, shrange=5.0)                                                  # 0..10 (how far into the tones the balance reaches)


def tone_is_neutral(t):
    if not t:
        return True
    d = TONE_DEFAULTS
    for k, v in d.items():
        cur = t.get(k, v)
        if isinstance(v, tuple):
            if any(abs(float(a) - b) > 1e-9 for a, b in zip(cur, v)):
                return False
        elif k in ("hirange", "shrange"):
            if abs(float(cur) - v) > 1e-9 and any(abs(float(a)) > 1e-9 for a in t.get("hi" if k == "hirange" else "sh", (0, 0, 0))):
                return False
        elif abs(float(cur) - v) > 1e-9:
            return False
    return True


def tone_shape(o, t, c=None):
    """Brightness, Lights / Darks / Whites / Blacks, Fade, colour balance of the shadows / mids / highlights and soft clipping, on the
    display-referred signal o (0..1; same axis as the S-curve). o is either one channel (c = 0, 1, 2) or has the 3 channels on its last
    axis (c = None). Returns o unclipped (the caller clips). Everything is separable per channel, so it can also be written as a Lightroom
    point curve."""
    if tone_is_neutral(t):
        return o
    g = lambda k: t.get(k, TONE_DEFAULTS[k])
    o = np.clip(o, 0, None)
    b = float(g("bright")) / 100.0
    if b:
        o = o ** (2.0 ** (-0.6 * b))
    oc = np.clip(o, 0, 1)
    A = 0.20
    adds = 0.0
    l, d, w, k = (float(g(n)) / 100.0 for n in ("lights", "darks", "whites", "blacks"))
    if l:
        adds = adds + A * l * (6.75 * oc * oc * (1 - oc))
    if d:
        adds = adds + A * d * (6.75 * oc * (1 - oc) ** 2)
    if w:
        adds = adds + A * w * oc ** 3
    if k:
        adds = adds + A * k * (1 - oc) ** 3
    o = o + adds
    f = 0.15 * float(g("fade")) / 100.0
    if f:
        o = f + (1 - f) * o
    oc = np.clip(o, 0, 1)

    def amount(key):
        a = np.asarray(g(key), np.float64) / 100.0
        return float(a[c]) if (c is not None and a.ndim) else a
    S = 0.10
    for key, wt in (("md", 4.0 * oc * (1 - oc)),
                    ("hi", oc ** (6.0 - 0.5 * float(g("hirange")))),
                    ("sh", (1 - oc) ** (6.0 - 0.5 * float(g("shrange"))))):
        a = amount(key)
        if np.any(a):
            o = o + S * a * wt
    if float(g("softhi")):
        kk = 0.88
        o = np.where(o > kk, kk + (1 - kk) * np.tanh((o - kk) / (1 - kk)), o)
    if float(g("softlo")):
        kk = 0.12
        o = np.where(o < kk, kk - kk * np.tanh((kk - o) / kk), o)
    return o


# ------------------------------------------------------------ camera RAW
RAW_EXTS = (".cr3", ".cr2", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".raf", ".orf", ".rw2", ".pef",
            ".dng", ".srw", ".iiq", ".3fr", ".erf", ".mef", ".kdc", ".dcr", ".x3f")
_XYZ_FROM_SRGB = np.array([[0.4124564, 0.3575761, 0.1804375],
                           [0.2126729, 0.7151522, 0.0721750],
                           [0.0193339, 0.1191920, 0.9503041]])          # linear sRGB -> XYZ (D65)


def python_info():
    return f"Python {sys.version.split()[0]}, {sys.executable}"


def pip_command():
    """the pip command that installs into exactly the Python that is running (a console python, not pythonw)"""
    exe = sys.executable
    d, n = os.path.split(exe)
    if n.lower() == "pythonw.exe":
        exe = os.path.join(d, "python.exe")
    return f'"{exe}" -m pip install rawpy'


def is_raw(path):
    return os.path.splitext(path)[1].lower() in RAW_EXTS


def _matrix_candidates(m):
    """camera -> sRGB matrices that LibRaw's colour matrix can stand for. Whether that matrix maps XYZ->camera
    (dcraw's convention) or camera->XYZ is not something to trust from memory, so every reading is built here and
    the right one is picked by comparing with LibRaw's own sRGB rendering (see camera_to_srgb)."""
    m = np.asarray(m, np.float64)[:3, :3]
    out = []
    for name, to_cam in (("XYZ->camera", lambda: m), ("camera->XYZ", lambda: np.linalg.inv(m))):
        try:
            cam_rgb = to_cam() @ _XYZ_FROM_SRGB                           # sRGB -> camera
            cam_rgb = cam_rgb / cam_rgb.sum(axis=1, keepdims=True)         # white balanced: sRGB white = camera (1,1,1)
            out.append((name, np.linalg.inv(cam_rgb)))
        except np.linalg.LinAlgError:
            pass
    out.append(("camera->sRGB", m))
    return out


def _midtone_pairs(a, b):
    ok = ((a.min(1) > 0.004 * 65535) & (a.max(1) < 0.90 * 65535)
          & (b.min(1) > 0.002 * 65535) & (b.max(1) < 0.95 * 65535))
    return a[ok], b[ok]


def camera_to_srgb(raw, rawpy, common):
    """-> (3x3 matrix camera RGB -> linear sRGB, how it was found, trustworthy?)
    LibRaw can render the same RAW as camera RGB and as sRGB. Both are linear, so the sRGB one must equal the camera
    one times a 3x3 matrix; that is used to check the matrices built from the camera profile and, if none of them
    fits, to fit one directly."""
    a = raw.postprocess(output_color=rawpy.ColorSpace.raw, half_size=True, **common).reshape(-1, 3)[::3]
    b = raw.postprocess(output_color=rawpy.ColorSpace.sRGB, half_size=True, **common).reshape(-1, 3)[::3]
    a, b = _midtone_pairs(a.astype(np.float64), b.astype(np.float64))
    if len(a) >= 2000:
        scored = []
        try:
            for name, M in _matrix_candidates(raw.rgb_xyz_matrix):
                if np.all(np.isfinite(M)):
                    scored.append((float(np.abs(a @ M.T - b).mean() / b.mean()), name, M))
        except Exception:
            pass
        if scored:
            print("  RAW matrix candidates (error vs LibRaw's sRGB): " +
                  ", ".join(f"{n} {100 * e:.2f}%" for e, n, _ in sorted(scored, key=lambda t: t[0])))
            err, name, M = min(scored, key=lambda t: t[0])
            if err < 0.03:
                return M, f"from the camera profile ({name}), matches LibRaw's own sRGB rendering within {100 * err:.2f}%", True
        if np.linalg.cond(a) < 200:                                        # enough colour variety to fit it directly
            X = np.linalg.lstsq(a, b, rcond=None)[0]
            err = float(np.abs(a @ X - b).mean() / b.mean())
            if err < 0.03:
                return X.T, f"fitted to LibRaw's own sRGB rendering (error {100 * err:.2f}%)", True
    return np.eye(3), "NOT FOUND (colours will be off)", False


class RawpyUnavailable(RuntimeError):
    pass


class DarktableUnavailable(RuntimeError):
    pass


def read_raw_rawpy(path):
    """Camera RAW (CR3, NEF, ARW, DNG ...) -> linear, camera-native 16-bit RGB as a BGR array (like read_image gives),
    plus its ColourSpace. No gamma, no colour conversion (so nothing is clipped by one), no auto brightness, the
    camera's white balance; the demosaic is LibRaw's default. Needs the 'rawpy' package."""
    try:
        import rawpy
    except ModuleNotFoundError as e:
        if (e.name or "").split(".")[0] != "rawpy":
            raise RawpyUnavailable(f"'rawpy' needs a module that is missing in this Python ({python_info()}): {e}")
        raise RawpyUnavailable(f"'rawpy' is not installed for the Python that runs this program ({python_info()}). "
                               f"Install it for THAT Python with:  {pip_command()}")
    except Exception as e:                      # e.g. "DLL load failed", numpy version clash: installed but unusable
        raise RawpyUnavailable(f"'rawpy' is installed but cannot be loaded by this Python ({python_info()}): "
                               f"{type(e).__name__}: {e}")
    common = dict(use_camera_wb=True, no_auto_bright=True, adjust_maximum_thr=0.0, gamma=(1, 1), output_bps=16)
    with contextlib.ExitStack() as st:
        try:
            raw = st.enter_context(rawpy.imread(st.enter_context(open(path, "rb"))))    # file object: any (Korean) path works
        except TypeError:
            raw = st.enter_context(rawpy.imread(path))
        if getattr(raw, "num_colors", 3) != 3:
            raise RuntimeError("only RGB cameras are supported (this RAW has %s colours)" % raw.num_colors)
        facts = []
        for label, attr in (("black levels", "black_level_per_channel"), ("white level", "white_level"),
                            ("camera WB", "camera_whitebalance"), ("colours", "color_desc")):
            try:
                facts.append(f"{label} {getattr(raw, attr)}")
            except Exception:
                pass
        lib = getattr(rawpy, "libraw_version", None)
        print(f"  RAW: rawpy {getattr(rawpy, '__version__', '?')}" + (f" / LibRaw {'.'.join(map(str, lib))}" if lib else "")
              + ("; " + "; ".join(facts) if facts else ""))
        M, how, ok = camera_to_srgb(raw, rawpy, common)
        rgb = raw.postprocess(output_color=rawpy.ColorSpace.raw, **common)
    sub = rgb[::8, ::8].reshape(-1, 3)
    print("  RAW data  zeros % (R,G,B): " + ", ".join(f"{100 * float((sub[:, c] == 0).mean()):.2f}" for c in range(3))
          + "   median: " + ", ".join(f"{int(np.median(sub[:, c]))}" for c in range(3))
          + "   p99.9: " + ", ".join(f"{int(np.percentile(sub[:, c], 99.9))}" for c in range(3)) + "   (of 65535)")
    bgr = np.ascontiguousarray(rgb[..., ::-1])
    del rgb, sub
    warn = None if ok else "the camera colour matrix could not be determined: colours are probably off"
    return (bgr, ColourSpace("camera RAW", gamma=1.0, to_srgb=M),
            f"rawpy: linear, camera white balance; camera->sRGB matrix {how}", warn)


# ---- darktable route: darktable-cli is a signed program, so it runs where unsigned Python extensions (rawpy) are blocked
_CLEAN_XMP = """<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="XMP Core 4.4.0-Exiv2">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
   xmlns:darktable="http://darktable.sf.net/"
   darktable:xmp_version="5"
   darktable:raw_params="0"
   darktable:auto_presets_applied="1"
   darktable:history_end="0">
   <darktable:history>
    <rdf:Seq/>
   </darktable:history>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>
"""


def find_darktable_cli():
    cands = []
    for c in (DARKTABLE_CLI, os.environ.get("DARKTABLE_CLI", "")):
        if c:
            cands.append(c)
    for n in ("darktable-cli", "darktable-cli.exe"):
        w = shutil.which(n)
        if w:
            cands.append(w)
    for key in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(key)
        if root:
            for pat in ("darktable*", os.path.join("Programs", "darktable*")):
                cands += sorted(glob.glob(os.path.join(root, pat, "bin", "darktable-cli.exe")), reverse=True)
    cands += ["/Applications/darktable.app/Contents/MacOS/darktable-cli", "/usr/bin/darktable-cli",
              "/usr/local/bin/darktable-cli", "/opt/darktable/bin/darktable-cli"]
    for c in cands:
        if os.path.isdir(c):                                           # the user gave the darktable folder
            for sub in ("bin", ""):
                for n in ("darktable-cli.exe", "darktable-cli"):
                    f = os.path.join(c, sub, n)
                    if os.path.isfile(f):
                        return f
        elif os.path.isfile(c):
            if "cli" not in os.path.basename(c).lower():                   # darktable.exe given: use its -cli sibling
                for n in ("darktable-cli.exe", "darktable-cli"):
                    sib = os.path.join(os.path.dirname(c), n)
                    if os.path.isfile(sib):
                        return sib
            return c
    return None


def _run_darktable(cmd, timeout=900):
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run(cmd, **kw)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"darktable-cli did not finish within {timeout} s")
    except OSError as e:
        raise RuntimeError(f"darktable-cli could not be started: {e}")
    return r.returncode, r.stdout.decode("utf-8", "replace")


def _ascii_tempdir():
    """a fresh temp folder whose path is plain ASCII (a Korean Windows user name in %TEMP% would otherwise end up in
    the paths handed to darktable-cli); falls back to the normal temp folder when no ASCII place is writable."""
    base = [tempfile.gettempdir()]
    if os.name == "nt":
        base += [os.environ.get("PUBLIC", ""), os.path.join(os.environ.get("SystemDrive", "C:") + os.sep, "Users", "Public"),
                 os.environ.get("ProgramData", "")]
    first = None
    for b in base:
        if not b or not os.path.isdir(b):
            continue
        try:
            d = tempfile.mkdtemp(prefix="negconv_", dir=b)
        except OSError:
            continue
        if d.isascii():
            if first:
                shutil.rmtree(first, ignore_errors=True)
            return d
        first = first or d
    if first:
        return first
    return tempfile.mkdtemp(prefix="negconv_")


def read_raw_darktable(path):
    """Camera RAW -> 16-bit linear TIFF made by darktable-cli in a temp folder (deleted afterwards) -> the usual
    reader. The workflow is set to "none" (no filmic / exposure / colour calibration), the output profile to linear
    Rec2020, a clean XMP replaces any history, and a private config + in-memory library keep the user's darktable
    (and its .xmp sidecars) untouched, also while the darktable window is open."""
    exe = find_darktable_cli()
    if exe is None:
        raise DarktableUnavailable("darktable-cli was not found (looked in PATH and the usual install folders"
                                   + (f"; the path given was {DARKTABLE_CLI!r}" if DARKTABLE_CLI else "")
                                   + ") - give its path (--darktable PATH)")
    tmp = _ascii_tempdir()
    try:
        src = os.path.join(tmp, "in" + os.path.splitext(path)[1].lower())
        shutil.copyfile(path, src)                          # ASCII name; no user .xmp sidecar next to it
        xmp = os.path.join(tmp, "clean.xmp")
        with open(xmp, "w", encoding="utf-8") as f:
            f.write(_CLEAN_XMP)
        cfg = os.path.join(tmp, "cfg")
        os.makedirs(cfg)
        out = os.path.join(tmp, "out.tif")
        tail = ["--core", "--configdir", cfg, "--library", ":memory:",
                "--conf", "plugins/darkroom/workflow=none",
                "--conf", "plugins/imageio/format/tiff/bpp=16",
                "--conf", "plugins/imageio/format/tiff/compress=0"]
        tries = [("clean xmp + linear Rec2020", True, True), ("linear Rec2020, no xmp", False, True),
                 ("default output profile", False, False)]
        last = ""
        for label, use_xmp, use_icc in tries:
            for old in glob.glob(os.path.join(tmp, "out*.tif*")):
                os.remove(old)
            cmd = ([exe, src] + ([xmp] if use_xmp else []) + [out]
                   + (["--icc-type", "LIN_REC2020"] if use_icc else []) + ["--apply-custom-presets", "0"] + tail)
            t0 = time.time()
            code, text = _run_darktable(cmd)
            hits = sorted(glob.glob(os.path.join(tmp, "out*.tif*")))
            if code == 0 and hits:
                secs = time.time() - t0
                break
            last = f"[{label}] exit code {code}; output: {text.strip()[-500:] or '(none)'}"
        else:
            raise RuntimeError("darktable-cli failed. Last try " + last + "  | command: " + " ".join(f'"{c}"' for c in cmd[:3]) + " ...")
        bgr = read_image(hits[0])
        cs = detect_colourspace(hits[0], bgr.dtype)
        warn = None
        if bgr.dtype == np.uint8:
            warn = "darktable wrote an 8-bit file - colour precision is poor (the bit-depth option was not accepted)"
        elif not cs.is_linear:
            warn = (f"darktable did not write a linear profile (got: {cs.name}): the data is gamma-encoded and the "
                    "wide-gamut advantage is probably lost (the output-profile option was not accepted)")
        return bgr, cs, f"darktable-cli [{label}], {cs.name}, {bgr.dtype}, {secs:.0f} s", warn
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def read_raw(path):
    """-> (BGR array, ColourSpace, description, warning or None). RAW_BACKEND decides: rawpy (fast, but it is an
    unsigned Python extension that Windows' Smart App Control may block) or darktable-cli; "auto" tries rawpy first."""
    if RAW_BACKEND == "darktable":
        return read_raw_darktable(path)
    try:
        return read_raw_rawpy(path)
    except RawpyUnavailable as e:
        if RAW_BACKEND == "rawpy":
            raise
        if "rawpy" not in _NOTED:
            _NOTED.add("rawpy")
            print(f"  note: rawpy cannot be used here -> camera RAW files are converted with darktable-cli instead.\n"
                  f"        ({str(e)[:300]})")
        try:
            return read_raw_darktable(path)
        except DarktableUnavailable as e2:
            raise RuntimeError(f"cannot read camera RAW. (1) rawpy: {e}   (2) darktable: {e2}")


# ------------------------------------------------- input colour space
_XYZ50_TO_SRGB = np.array([[3.1338561, -1.6168667, -0.4906146],
                           [-0.9787684, 1.9161415, 0.0334540],
                           [0.0719453, -0.2289914, 1.4052427]])


class ColourSpace:
    """Transfer curve + primaries of the input file. sRGB keeps the original analytic code path (to_srgb is None);
    anything else is decoded with its own curve and converted to sRGB primaries at the very end."""

    def __init__(self, name, gamma=None, table=None, to_srgb=None):
        self.name, self.gamma, self.table, self.to_srgb = name, gamma, table, to_srgb
        if gamma is None and table is None:                          # sRGB
            self.noise_k = 1.04                                      # = log10(e) * 2.4
        else:
            g = gamma if gamma is not None else float(np.log(max(self.decode(np.float64(0.5)), 1e-9)) / np.log(0.5))
            self.noise_k = float(np.log10(np.e) * np.clip(g, 1.0, 3.0))

    @property
    def is_srgb(self):
        return self.gamma is None and self.table is None

    @property
    def is_linear(self):
        if self.is_srgb:
            return False
        return abs(float(self.decode(np.float64(0.5))) - 0.5) < 0.01

    def decode(self, x):
        """encoded 0..1 -> linear light"""
        if self.is_srgb:
            return srgb_to_lin(x)
        if self.gamma is not None:
            return np.power(np.maximum(x, 0), self.gamma)
        xs = np.linspace(0.0, 1.0, len(self.table))
        return np.interp(x, xs, self.table)

    def encode(self, y):
        """linear light -> encoded 0..1"""
        if self.is_srgb:
            return lin_to_srgb(y)
        if self.gamma is not None:
            return np.power(np.clip(y, 0, None), 1.0 / self.gamma)
        xs = np.linspace(0.0, 1.0, len(self.table))
        return np.interp(y, self.table, xs)


SRGB = ColourSpace("sRGB")
LINEAR = ColourSpace("linear (no profile)", gamma=1.0)      # linear light, primaries taken as sRGB's
PROPHOTO = ColourSpace("ProPhoto RGB", gamma=1.8, to_srgb=_XYZ50_TO_SRGB @ np.array(
    [[0.7977, 0.1352, 0.0313], [0.2880, 0.7119, 0.0001], [0.0000, 0.0000, 0.8249]]))


def _tiff_icc(path):
    """the embedded ICC profile of a (classic) TIFF, or None"""
    try:
        with open(path, "rb") as f:
            h = f.read(8)
            if h[:2] not in (b"II", b"MM"):
                return None
            e = "<" if h[:2] == b"II" else ">"
            if struct.unpack(e + "H", h[2:4])[0] != 42:
                return None
            f.seek(struct.unpack(e + "I", h[4:8])[0])
            n = struct.unpack(e + "H", f.read(2))[0]
            for _ in range(n):
                tag, _typ, cnt, val = struct.unpack(e + "HHI4s", f.read(12))
                if tag == 34675:
                    f.seek(struct.unpack(e + "I", val)[0])
                    return f.read(cnt)
    except (OSError, struct.error):
        return None
    return None


def _icc_tags(icc):
    tags = {}
    for i in range(struct.unpack(">I", icc[128:132])[0]):
        sig, off, size = struct.unpack(">4sII", icc[132 + 12 * i:144 + 12 * i])
        tags[sig] = icc[off:off + size]
    return tags


def _icc_curve(d):
    """-> ("gamma", g) or ("table", samples of the curve at linspace(0, 1, n))"""
    if d[:4] == b"curv":
        n = struct.unpack(">I", d[8:12])[0]
        if n == 0:
            return "gamma", 1.0
        if n == 1:
            return "gamma", struct.unpack(">H", d[12:14])[0] / 256.0
        return "table", np.frombuffer(d[12:12 + 2 * n], ">u2").astype(np.float64) / 65535.0
    if d[:4] == b"para":
        ft = struct.unpack(">H", d[8:10])[0]
        npar = {0: 1, 1: 3, 2: 4, 3: 5, 4: 7}[ft]
        p = [struct.unpack(">i", d[12 + 4 * i:16 + 4 * i])[0] / 65536.0 for i in range(npar)]
        p += [0.0] * (7 - len(p))
        g, a, b, c, dd, e, f = p
        x = np.linspace(0.0, 1.0, 4096)
        lin = np.maximum(a * x + b, 0) ** g
        if ft == 0:
            y = x ** g
        elif ft == 1:
            y = np.where(x >= -b / a, lin, 0.0)
        elif ft == 2:
            y = np.where(x >= -b / a, lin + c, c)
        elif ft == 3:
            y = np.where(x >= dd, lin, c * x)
        else:
            y = np.where(x >= dd, lin + e, c * x + f)
        return "table", np.maximum.accumulate(np.clip(y, 0, 1))
    raise ValueError("unsupported tone curve")


def _cs_from_icc(icc):
    tags = _icc_tags(icc)
    desc = tags.get(b"desc", b"")
    text = desc.decode("latin1").replace("\x00", "")
    if desc[:4] == b"desc" and len(desc) > 12:                      # ICC v2 text description
        name = desc[12:12 + max(struct.unpack(">I", desc[8:12])[0] - 1, 0)].decode("latin1").strip()
    else:
        name = ""
    name = name or "ICC profile"
    kind, val = _icc_curve(tags[b"rTRC"])
    if "sRGB" in text and not (kind == "gamma" and abs(val - 1.0) < 0.05):     # (a linear "sRGB" profile is not sRGB)
        return SRGB
    cols = []
    for k in (b"rXYZ", b"gXYZ", b"bXYZ"):
        cols.append([struct.unpack(">i", tags[k][8 + 4 * i:12 + 4 * i])[0] / 65536.0 for i in range(3)])
    to_srgb = _XYZ50_TO_SRGB @ np.array(cols).T
    if not np.allclose(to_srgb @ np.ones(3), 1.0, atol=0.03):
        raise ValueError("white point does not map to white")
    if kind == "gamma":
        return ColourSpace(name, gamma=val, to_srgb=to_srgb)
    return ColourSpace(name, table=val, to_srgb=to_srgb)


def detect_colourspace(path, dtype=None):
    if INPUT_SPACE == "srgb":
        return SRGB
    if INPUT_SPACE == "prophoto":
        return PROPHOTO
    if INPUT_SPACE == "linear":
        return LINEAR
    unknown = LINEAR if (dtype is not None and np.dtype(dtype).kind == "f") else SRGB     # float files are linear
    icc = _tiff_icc(path)
    if icc is None:
        return unknown
    try:
        return _cs_from_icc(icc)
    except Exception as e:
        print(f"  WARNING: colour profile of the file not understood ({e}) -> treated as {unknown.name}")
        return unknown


def estimate_blue_noise(blue, maxv):
    """Noise of the blue channel where it is darkest (robust, from the high-pass residual of the centre of the frame),
    as a fraction of full scale. Linear data has no gamma curve to turn the noise floor into "so many sRGB levels",
    so here the thresholds of the blue model follow the measured noise instead."""
    H, W = blue.shape
    x = np.ascontiguousarray(blue[int(H * 0.2):int(H * 0.8), int(W * 0.2):int(W * 0.8)], dtype=np.float32)
    bl = cv2.GaussianBlur(x, (0, 0), 2.0)
    res = x - cv2.GaussianBlur(x, (0, 0), 0.8)
    m = bl <= np.percentile(bl[::4, ::4], 2.0)                      # the darkest 2 % of the blue channel
    r = res[m]
    sig = 1.4826 * float(np.median(np.abs(r - np.median(r)))) / 0.79   # /0.79: the residual of white noise is that much smaller
    return float(np.clip(sig, 0.5 / (maxv if maxv > 1.0 else 65535.0), 0.02))


def blue_levels(maxv):
    """(lost below, trusted above, noise) of the blue channel in raw units. They are defined for sRGB-encoded data
    (BLUE_CLIP etc.) and converted to the input's own curve, so that they mean the same amount of light."""
    if CS is None or CS.is_srgb:
        return BLUE_CLIP * maxv, BLUE_FULL * maxv, BLUE_NOISE * maxv
    if CS.is_linear and NOISE_LIN:                                  # same multiples of the noise as for sRGB data
        sg = NOISE_LIN * maxv
        return 3.55 * sg, 8.05 * sg, sg
    lin_c, lin_f = srgb_to_lin(BLUE_CLIP), srgb_to_lin(BLUE_FULL)
    sig_lin = BLUE_NOISE / 12.92                                    # BLUE_NOISE sits on sRGB's linear toe
    h = 0.05 * lin_c
    slope = (CS.encode(lin_c + h) - CS.encode(lin_c - h)) / (2 * h)
    return float(CS.encode(lin_c) * maxv), float(CS.encode(lin_f) * maxv), float(sig_lin * slope * maxv)


def chroma_denoise(bgr8, scale=0.5):
    # 8-bit source: blue channel of an orange-masked negative is very coarse -> smooth chroma only
    lab = cv2.cvtColor(bgr8, cv2.COLOR_BGR2LAB)
    small = cv2.resize(lab, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    for c in (1, 2):
        ch = np.ascontiguousarray(small[..., c])
        ch = cv2.bilateralFilter(ch, 9, 14, 7)
        ch = cv2.bilateralFilter(ch, 9, 14, 7)
        small[..., c] = ch
    up = cv2.resize(small, (lab.shape[1], lab.shape[0]), interpolation=cv2.INTER_CUBIC)
    lab[..., 1:] = up[..., 1:]
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


# ------------------------------------------------- blue channel reconstruction
# Seen through the orange mask, a DENSE negative lets almost no blue light through. In a camera-developed TIFF the
# blue channel is therefore clipped to exactly 0 wherever the scene is bright or blue (measured on real scans: 5-78 %
# of the frame, starting about 1.4 density above the film base on Ektar, 0.95 on Gold). Read as a density, 0 means
# "infinitely dense", and the positive turns blue. The true value is unknown but not arbitrary:
#   * it is at least as dense as the clipping level (that is all "clipped" tells us), and
#   * blue density follows green density along the film's neutral axis (slope kappa, a property of the film),
#     plus a little of the red-vs-green colour difference u (blue sky: red is low).
# A censored (Tobit) regression  B = a + kappa*G + beta*u  is fitted on the pixels where blue is still measurable;
# for clipped pixels the conditional mean E[B | B >= clip level] is used. kappa is estimated over all frames of a
# film at once (prepare_roll), because one frame with 50-80 % clipping says little about it.
# This is a reconstruction, not a measurement: for true colour the scan itself has to be exposed/developed so that
# blue is not clipped (see the advice printed with the warning).
def _pdf(x):
    return np.exp(-0.5 * x * x) / np.sqrt(2.0 * np.pi)


def _cdf(x):
    z = np.abs(x) / np.sqrt(2.0)                      # Abramowitz-Stegun 7.1.26, abs. error 1.5e-7
    t = 1.0 / (1.0 + 0.3275911 * z)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t
               + 0.254829592) * t * np.exp(-z * z)
    return 0.5 * (1.0 + np.sign(x) * y)


def _lam(a):
    """inverse Mills ratio pdf(a) / (1 - cdf(a)); 1 - cdf loses all precision for a > 5, so a > 3 uses the
    continued fraction a + 1/(a + 2/(a + 3/(a + ...)))"""
    a = np.maximum(np.asarray(a, np.float64), -35.0)
    out = np.empty_like(a)
    lo = a < 3.0
    out[lo] = _pdf(a[lo]) / np.maximum(1.0 - _cdf(a[lo]), 1e-300)
    x = a[~lo]
    t = x.copy()
    for k in range(40, 0, -1):
        t = x + k / t
    out[~lo] = t
    return out


def _smooth(x):
    x = np.clip(x, 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


def tobit_fit(X, y, c, cens, iters=60):
    """Right-censored linear regression (Tobit), maximum likelihood by Newton's method on the concave
    Olsen (1978) parametrisation. X (n,p); y (n,) valid where ~cens; c (n,) clip level per sample.
    Returns (weights, sigma)."""
    X, y, c = np.asarray(X, np.float64), np.asarray(y, np.float64), np.asarray(c, np.float64)
    n, p = X.shape
    obs = ~cens
    Xo, yo, Xc, cc = X[obs], y[obs], X[cens], c[cens]
    no = len(yo)
    w0 = np.linalg.lstsq(Xo, yo, rcond=None)[0]
    s0 = max(float(np.std(yo - Xo @ w0)), 0.05)
    th = np.concatenate([w0 / s0, [1.0 / s0]])        # gamma = w / sigma, h = 1 / sigma
    XtX, Xty, yy = Xo.T @ Xo, Xo.T @ yo, float(yo @ yo)

    def fgh(th):
        g, h = th[:p], th[p]
        r = h * yo - Xo @ g
        ll = no * np.log(h) - 0.5 * float(r @ r)
        grad = np.zeros(p + 1)
        H = np.zeros((p + 1, p + 1))
        grad[:p] = Xo.T @ r
        grad[p] = no / h - float(r @ yo)
        H[:p, :p] = -XtX
        H[:p, p] = Xty
        H[p, :p] = Xty
        H[p, p] = -no / h ** 2 - yy
        if len(cc):
            a = np.maximum(h * cc - Xc @ g, -35.0)
            lam = _lam(a)
            ll += float(np.sum(-0.5 * a * a - 0.9189385332 - np.log(lam)))     # log(1 - cdf(a))
            lp = lam * (lam - a)
            grad[:p] += Xc.T @ lam
            grad[p] -= float(lam @ cc)
            H[:p, :p] -= (Xc * lp[:, None]).T @ Xc
            H[:p, p] += Xc.T @ (lp * cc)
            H[p, :p] += Xc.T @ (lp * cc)
            H[p, p] -= float(np.sum(lp * cc * cc))
        return ll, grad, H

    ll, grad, H = fgh(th)
    for _ in range(iters):
        try:
            step = np.linalg.solve(H - 1e-9 * np.eye(p + 1), -grad)
        except np.linalg.LinAlgError:
            break
        t, ok = 1.0, False
        while t > 1e-4:
            th2 = th + t * step
            if th2[p] > 0:
                ll2, g2, H2 = fgh(th2)
                if np.isfinite(ll2) and ll2 >= ll - 1e-9:
                    ok = True
                    break
            t *= 0.5
        if not ok:
            break
        done = abs(ll2 - ll) < 1e-9 * max(1.0, abs(ll))
        th, ll, grad, H = th2, ll2, g2, H2
        if done:
            break
    sig = 1.0 / th[p]
    return th[:p] * sig, sig


def _d_of_raw(raw, perf_b, base_b, maxv):
    """density (relative to the film base) that a raw blue value corresponds to"""
    return float(-np.log10(CS.decode(np.float64(raw) / maxv) / perf_b / base_b))


def blue_samples(D, rawB, box, perf_b, base_b, maxv, step=8, inset=30):
    """small sample of the frame interior: densities, raw blue, and which blue values count as lost"""
    x0, y0, x1, y1 = box
    sl = (slice(y0 + inset, y1 - inset, step), slice(x0 + inset, x1 - inset, step))
    d = D[sl].reshape(-1, 3)
    rb = rawB[sl].reshape(-1).astype(np.float32)
    T = blue_levels(maxv)[0]
    return dict(DR=d[:, 0].copy(), DG=d[:, 1].copy(), DB=d[:, 2].copy(), cens=rb < T,
                c=_d_of_raw(T, perf_b, base_b, maxv))


def _even_subset(n, k):
    """k evenly spread indices out of n (deterministic). numpy.random is deliberately not used: its extension modules
    are blocked by Windows Smart App Control on some PCs ('DLL load failed while importing _bounded_integers')."""
    return np.linspace(0, n - 1, k).astype(np.int64)


def fit_blue_group(samples):
    """fit the blue model on the pooled samples of one film (one or more frames)"""
    DR = np.concatenate([s["DR"] for s in samples]).astype(np.float64)
    DG = np.concatenate([s["DG"] for s in samples]).astype(np.float64)
    DB = np.concatenate([s["DB"] for s in samples]).astype(np.float64)
    cens = np.concatenate([s["cens"] for s in samples])
    c = np.concatenate([np.full(len(s["DG"]), s["c"]) for s in samples])
    if len(DG) > 1500000:
        idx = _even_subset(len(DG), 1500000)
        DR, DG, DB, cens, c = DR[idx], DG[idx], DB[idx], cens[idx], c[idx]
    frac = float(cens.mean())
    m = DG > 0.05                                           # neutral axis of red vs green: orthogonal fit
    xm, ym = DG[m].mean(), DR[m].mean()
    ev, V = np.linalg.eigh(np.cov(np.stack([DG[m] - xm, DR[m] - ym])))
    rho = float(V[1, -1] / V[0, -1])
    u = DR - rho * DG
    su = float(u.std()) + 1e-6
    us = u / su
    one = np.ones_like(DG)
    w, sig = tobit_fit(np.stack([one, DG, us], 1), DB, c, cens)
    kappa_free = float(w[1])
    # a frame with most of its blue lost says little about the slope: lean on the typical value of the film,
    # the more so the less blue was measurable and the fewer frames there are
    wt = float(np.clip((1.0 - frac) * np.sqrt(len(samples)), 0.0, 1.0))
    kappa = float(np.clip(KAPPA_PRIOR + (kappa_free - KAPPA_PRIOR) * wt, KAPPA_RANGE[0], KAPPA_RANGE[1]))
    if abs(kappa - kappa_free) > 1e-6:                      # slope pinned: refit the remaining coefficients
        w2, sig = tobit_fit(np.stack([one, us], 1), DB - kappa * DG, c - kappa * DG, cens)
        a, beta = float(w2[0]), float(w2[1])
    else:
        a, beta = float(w[0]), float(w[2])
    return dict(a=a, kappa=kappa, beta=beta, rho=rho, su=su, sig=float(sig), frac=frac, n=len(samples),
                kappa_free=kappa_free)


def apply_blue_model(D, rawB, m, perf_b, base_b, maxv, rows=400):
    """replace the blue density where blue is lost (in place, in row chunks)"""
    T_c, T_full, s_raw = blue_levels(maxv)
    c = _d_of_raw(T_c, perf_b, base_b, maxv)
    a, kap, beta, rho, su, sig = m["a"], m["kappa"], m["beta"], m["rho"], m["su"], m["sig"]
    for r in range(0, D.shape[0], rows):
        d = D[r:r + rows]
        rb = rawB[r:r + rows].astype(np.float32)
        dg, dr, db = d[..., 1], d[..., 0], d[..., 2]
        mu = a + kap * dg + beta * ((dr - rho * dg) / su)             # what green/red say about blue
        clipped = (mu + sig * _lam((c - mu) / sig)).astype(np.float32)   # E[B | B >= c]
        sm = CS.noise_k * s_raw / np.maximum(rb, 1.0 if maxv > 1.0 else 1.5e-5)                       # noise of the measured value (density units)
        wm = sig ** 2 / (sig ** 2 + sm ** 2)                          # precision weighting: measured vs model
        meas = (1.0 - wm) * mu + wm * db
        s = _smooth((rb - T_c) / (T_full - T_c))
        d[..., 2] = (1.0 - s) * clipped + s * meas


_ANALYSIS = {}        # (path, mtime, size, box) -> result of analyze(); re-running a few frames costs nothing


def analyze(path, manual_box=None):
    """pass 1 for one file: light source, film base, frame, and a small sample for the blue model"""
    key = (os.path.abspath(path), os.path.getmtime(path), os.path.getsize(path),
           tuple(manual_box) if manual_box else None)
    if key in _ANALYSIS:
        return _ANALYSIS[key]
    with contextlib.redirect_stdout(io.StringIO()):
        bgr, maxv, H, W, D, comps, perf, base, problems = _light_and_density(path)
        box = _frame_box(D, comps, H, W, manual_box, [])
    smp = blue_samples(D, bgr[..., 0], box, float(perf[2]), float(base[2]), maxv)
    info = dict(samples=smp, frac=float(smp["cens"].mean()), base_density=-np.log10(np.asarray(base, np.float64)),
                cs=CS.name)
    _ANALYSIS[key] = info
    return info


def prepare_roll(paths, manual_box=None, progress=None, should_stop=None):
    """pass 1 over all files: group them by film base colour and fit ONE blue model per film (ROLL)."""
    global LAST_LIGHT
    ROLL.clear()
    infos = []
    for k, p in enumerate(paths):
        if should_stop is not None and should_stop():
            break
        if progress is not None:
            progress(k, len(paths), p)
        if is_raw(p):                       # decoding a RAW takes seconds; linear data has its blue measured anyway
            if "rollraw" not in _NOTED:
                _NOTED.add("rollraw")
                print("  camera RAW files are not part of the film analysis (converted on their own)")
            continue
        try:
            info = analyze(p, manual_box)
        except Exception as e:                         # that file will be fitted on its own later
            print(f"  analysis skipped for {os.path.basename(p)}: {e}")
            continue
        infos.append((p, info))
        print(f"  analysed {os.path.basename(p)}: blue lost in {100 * info['frac']:.0f}% of the frame")
    LAST_LIGHT = None
    groups = []
    for p, info in infos:
        for g in groups:
            if (g[0][1]["cs"] == info["cs"]
                    and np.all(np.abs(g[0][1]["base_density"] - info["base_density"]) < np.array([0.10, 0.10, 0.15]))):
                g.append((p, info))
                break
        else:
            groups.append([(p, info)])
    for gi, g in enumerate(groups, 1):
        if max(i["frac"] for _, i in g) < BLUE_MIN_FRAC:
            continue
        m = fit_blue_group([i["samples"] for _, i in g])
        for p, _ in g:
            ROLL[os.path.abspath(p)] = m
        print(f"  film group {gi}: {len(g)} frame(s), base density {np.round(g[0][1]['base_density'], 2)}, "
              f"blue lost in {100 * m['frac']:.0f}% -> blue/green slope kappa = {m['kappa']:.2f} "
              f"(free fit {m['kappa_free']:.2f})")


# ------------------------------------------------------ perforations
def _hole_row(rects, upper):
    """the largest set of equal rectangles on one line at the film's pitch (4.75 mm; a hole is 1.98 mm wide along the film = pitch / 2.4).
    The line is the edge of the holes that faces the picture: the outer edge may be cut off by the edge of the photo."""
    def inner(r): return r[2] + (r[4] if upper else 0)
    best = []
    for first in rects:
        _, x0, _, w0, h0 = first
        c0x = x0 + w0 / 2.0
        grp = [r for r in rects if 0.8 < r[3] / w0 < 1.25 and abs(inner(r) - inner(first)) < 0.15 * w0 + 0.06 * abs(r[1] + r[3] / 2.0 - c0x)]
        if len(grp) < 2 or len(grp) <= len(best):
            continue
        cx = np.array([r[1] + r[3] / 2.0 for r in grp]) - c0x
        fits = [None, 0]
        for pitch in np.linspace(2.0 * w0, 2.9 * w0, 91):                  # (soft or clipped edges change the width a little, so the pitch is searched)
            off = np.abs(cx / pitch - np.round(cx / pitch)) * pitch
            ok = off < 0.10 * w0 + 0.004 * np.abs(cx)
            if ok.sum() > fits[1]:
                fits = [ok, int(ok.sum())]
        if fits[1] > len(best):
            best = [r for r, k in zip(grp, fits[0]) if k]
    return best


def find_perforations(gray, H, W):
    """Perforation holes = equal, bright, upright rectangles in a row at the film's pitch, along the top / bottom of the photo.
    No single brightness separates them in every scan: the strip holds three things (light, bare film, picture / edge print), and which two an
    automatic threshold parts depends on the exposure - with a bright render it parted film from picture, and holes and film became one blob.
    So many thresholds are tried, every upright rectangle that shows up at any of them is collected, and the ones that form a row are the holes.
    (That also finds holes that are not equally bright, and one row is enough.)"""
    f = max(1, int(round(W / 2400.0)))
    g = cv2.resize(gray, (W // f, H // f), interpolation=cv2.INTER_AREA) if f > 1 else gray
    h, w = g.shape
    rows = []
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
    for y_off, sl in ((0, slice(0, int(h * 0.25))), (int(h * 0.75), slice(int(h * 0.75), h))):
        upper = y_off == 0
        b8 = np.clip(g[sl] * 255.0, 0, 255).astype(np.uint8)
        lo, hi = np.percentile(b8[::4, ::4], [20, 99.8])
        seen = []                                                 # per rectangle: all versions of it at the different thresholds
        for t in np.unique(np.linspace(lo, hi - 1.0, 28).astype(int)):
            mask = cv2.morphologyEx((b8 > t).astype(np.uint8), cv2.MORPH_OPEN, kernel)
            n, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
            for x, y, bw, bh, a in stats[1:]:
                y += y_off
                cut = y <= 0 if upper else y + bh >= h                # the photo ends inside the hole: what is left of it still counts
                if x <= 0 or x + bw >= w or bw < 30 or not (
                        (0.25 < bh / float(bw) < 1.8 and a > 0.75 * bw * bh) if cut
                        else (1.15 < bh / float(bw) < 1.8 and a > 0.85 * bw * bh)):                  # solid, upright rectangle
                    continue
                for s in seen:
                    q = s[len(s) // 2]
                    if abs(q[1] + q[3] / 2.0 - x - bw / 2.0) < 0.3 * bw and abs(q[2] + q[4] / 2.0 - y - bh / 2.0) < 0.3 * bh:
                        s.append((0, int(x), int(y), int(bw), int(bh)))
                        break
                else:
                    seen.append([(0, int(x), int(y), int(bw), int(bh))])
        rects = [sorted(s, key=lambda r: r[3] * r[4])[len(s) // 2] for s in seen]          # its middle version: the edge at half height
        found = []                                                # every row of 3 or more, with its brightness
        while len(found) < 4:
            row = _hole_row(rects, upper)
            if len(row) < 3:
                break
            level = float(np.median([np.median(g[r[2] + r[4] // 4: r[2] + 3 * r[4] // 4 + 1, r[1] + r[3] // 4: r[1] + 3 * r[3] // 4 + 1]) for r in row]))
            found.append((level, row))
            rects = [r for r in rects if r not in row]
        rows.append(found)
    # The holes show the bare light, nothing is brighter. A darker row is something else: their reflection in the film holder, edge print
    light = max((level for found in rows for level, _ in found), default=0.0)
    rows = [max((row for level, row in found if level > 0.75 * light), key=len, default=[]) for found in rows]
    big = max(rows, key=len)
    if not big:
        raise RuntimeError("no perforations found (are they along the top/bottom edge?)")
    mw = np.median([r[3] for r in big])                                # (both rows must be the same holes)
    comps = [(i + 1, x * f, y * f, bw * f, bh * f) for i, (_, x, y, bw, bh) in enumerate(rows[0] + rows[1]) if 0.8 < bw / mw < 1.25]
    if len(comps) < MIN_HOLES:
        raise RuntimeError(f"only {len(comps)} perforations found (need at least {MIN_HOLES})")
    return comps


def hole_colour(lin, c):
    """median linear RGB of the central part of one perforation (stays clear of its soft edges)"""
    _, x, y, w, h = c
    return np.median(lin[y + h // 4: y + 3 * h // 4, x + w // 4: x + 3 * w // 4].reshape(-1, 3), axis=0)


def rebate_base(lin_wb, comps, H):
    """film-base colour: the strip between two NEIGHBOURING holes of the same row"""
    samples = []
    for is_top in (True, False):
        row = sorted([c for c in comps if (c[2] < H / 2) == is_top], key=lambda t: t[1])
        if len(row) < 2:
            continue
        pitch = np.median(np.diff([c[1] for c in row]))
        for a, b in zip(row[:-1], row[1:]):
            if not (0.8 * pitch < b[1] - a[1] < 1.25 * pitch):      # a hole is missing in between
                continue
            x0, x1 = a[1] + a[3] + 40, b[1] - 40
            yc = a[2] + a[4] // 2
            y0, y1 = yc - a[4] // 4, yc + a[4] // 4
            if x1 > x0:
                samples.append(np.median(lin_wb[y0:y1, x0:x1].reshape(-1, 3), axis=0))
    if not samples:
        raise RuntimeError("could not measure the film base between the perforations")
    return np.median(np.array(samples), axis=0)


# -------------------------------------------------- frame detection
# 35 mm film (ISO 1007): perforation pitch 4.75 mm, 25.4 mm between the two rows of holes, picture gate 24 x 36 mm.
MM_PITCH = 4.75
ROWS_MM = 25.4                            # inner edge of the upper holes -> inner edge of the lower holes
FRAME_H_MM, FRAME_W_MM = 24.15, 36.0      # what camera gates really expose (24.0..24.3 / 35.7..36.3)
EDGE_GAP_MM = 0.60                        # hole edge -> picture edge (measured 0.4..0.8)


def _film_geometry(comps, H):
    """(px per mm, slope of the film, y of the inner edge of the upper / lower holes as functions of x)
    from the perforations. One row is enough (the other one is 25.4 mm away); None when there is no usable row"""
    top = [c for c in comps if c[2] < H / 2]
    bot = [c for c in comps if c[2] >= H / 2]
    rows = [g for g in (top, bot) if len(g) >= 2]
    if not rows:
        return None
    pitches = []
    for grp in rows:
        d = np.diff(sorted(c[1] for c in grp))
        pitches += [v for v in d if 0.8 * np.median(d) < v < 1.25 * np.median(d)]
    s = float(np.median(pitches)) / MM_PITCH
    fits = []
    for grp, off in ((top, True), (bot, False)):
        if len(grp) < 2:                                         # this row is cut off by the edge of the photo: placed from the other one
            fits.append(None)
            continue
        x = np.array([c[1] + c[3] / 2.0 for c in grp])
        y = np.array([c[2] + (c[4] if off else 0) for c in grp], float)
        sl = np.median([(y[j] - y[i]) / (x[j] - x[i]) for i in range(len(x)) for j in range(len(x)) if x[j] - x[i] > 4 * s]) \
            if np.ptp(x) > 4 * s else 0.0
        fits.append((float(sl), float(np.median(y - sl * x))))
    if fits[0] is None:
        fits[0] = (fits[1][0], fits[1][1] - ROWS_MM * s)
    if fits[1] is None:
        fits[1] = (fits[0][0], fits[0][1] + ROWS_MM * s)
    slope = 0.5 * (fits[0][0] + fits[1][0])
    if abs(slope) > 0.06:
        return None
    return s, slope, fits[0], fits[1]


def detect_frame(D, comps, H, W, debug=None):
    """the picture area -> ((x0, y0, x1, y1), sure) or None when the film itself cannot be laid out (no 35 mm perforation rows).
    Where a frame can be is known from the film: the perforations give the scale and the angle, the picture sits 24 mm high between the two
    rows of holes and is 36 mm wide. Only within that does the density decide: an edge is a line where bare film ends on (almost) the whole
    height, and all four edges are chosen together. So a dark part of the picture (= bare film, no visible edge) no longer lets a line
    INSIDE the picture - a windscreen, a horizon - win as the frame's edge, which is what the earlier version did.
    sure = False: neither side edge is visible (an almost black picture): the position along the film is then a guess."""
    geo = _film_geometry(comps, H)
    if geo is None:
        return None
    s_full, slope, ftop, fbot = geo
    step = max(1, int(round(W / 1200.0)))
    w, h = W // step, H // step
    Ds = cv2.resize(D, (w, h), interpolation=cv2.INTER_AREA).astype(np.float32)
    s = s_full / step
    cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
    # film straightened: x' along the film, y' across it (the angle is a fraction of a degree)
    ang = np.arctan(slope)
    ca, sa = float(np.cos(ang)), float(np.sin(ang))
    Minv = np.array([[ca, -sa, cx - ca * cx + sa * cy], [sa, ca, cy - sa * cx - ca * cy]])       # straightened -> picture
    Ds = cv2.warpAffine(Ds, Minv, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)

    def straight_y(fit):
        x, y = cx, (fit[0] * cx * step + fit[1]) / step
        return -sa * (x - cx) + ca * (y - cy) + cy
    ya, yb = straight_y(ftop), straight_y(fbot)                  # inner edge of the upper / lower holes
    if yb - ya < 22 * s or yb - ya > 29 * s:                     # not 35 mm film with two rows of holes (nominal 25.4 mm)
        return None

    # film base along the film (light fall-off, stray light): measured between the holes of both rows, then taken off
    base = []
    for is_top in (True, False):
        y0, y1 = (max(0.0, ya - 2.1 * s), ya - 0.7 * s) if is_top else (yb + 0.7 * s, min(float(h), yb + 2.1 * s))
        if y1 - y0 < 0.3 * s:                                     # the photo ends inside the holes: the little that is left of the strip
            y0, y1 = (max(0.0, ya - 0.8 * s), ya - 0.1 * s) if is_top else (yb + 0.1 * s, min(float(h), yb + 0.8 * s))
        y0, y1 = int(y0), int(y1)
        xs_c = sorted((c[1] + c[3] / 2.0) / step for c in comps if (c[2] < H / 2) == is_top)
        pts, vals = [], []
        for a, b in zip(xs_c[:-1], xs_c[1:]):
            if b - a > 1.25 * MM_PITCH * s or y1 - y0 < 3:
                continue
            m = 0.5 * (a + b)
            pts.append(m)
            vals.append(np.median(Ds[y0:y1, int(m - 0.6 * s):int(m + 0.6 * s) + 1].reshape(-1, 3), axis=0))
        if len(pts) >= 2:
            vals = np.array(vals)
            base.append(np.stack([np.interp(np.arange(w), pts, vals[:, c]) for c in range(3)], 1))
    if not base:
        base = [np.zeros((w, 3), np.float32)]
    t = np.clip((np.arange(h) - ya) / (yb - ya), 0, 1)[:, None, None]
    Ds = Ds - (base[0][None] * (1 - t) + base[-1][None] * t).astype(np.float32)
    v = np.clip(Ds.max(axis=2), 0.0, 1.0)                         # exposure only ever ADDS density: 0 = bare film

    FULL = 0.12                                                  # a density step this big counts as a full "edge here"

    def edge_evidence(img, side):
        """img: (lines, positions). For every position: the share of lines that step from bare film (outside) to picture (inside);
        picture content in the strip just outside counts against it. side -1: outside is on the left / above."""
        if side > 0:
            return edge_evidence(img[:, ::-1], -1)[::-1]
        n = img.shape[1]
        c = np.concatenate([np.zeros((img.shape[0], 1), np.float32), np.cumsum(img, axis=1)], axis=1)
        def mean(a, b):
            a, b = np.clip(a, 0, n), np.clip(b, 0, n)
            return (c[:, b] - c[:, a]) / np.maximum(b - a, 1)
        p = np.arange(n)
        k, g = max(2, int(round(0.25 * s))), max(1, int(round(0.06 * s)))
        outer = mean(p - g - k, p - g)
        inner = np.minimum(mean(p + g, p + g + k), 1.5 * mean(p + g, p + g + 3 * k))      # (a thin line inside the picture is not an edge)
        far = mean(p - int(round(0.7 * s)), p - g)
        ev = np.clip((inner - outer) / FULL, 0, 1).mean(axis=0) - np.clip(far / FULL, 0, 1).mean(axis=0)
        ev[:g + k] = 0.0                                         # nothing visible outside: no evidence either way
        return ev

    def blocks(img, n):                                          # average n lines into one: less grain noise
        m = img.shape[0] // n * n
        return img[:m].reshape(m // n, n, -1).mean(axis=1) if m else img

    # ---- across the film. The neighbouring frames come from the same camera gate, so the whole width of the scan votes.
    nb = max(1, int(round(0.15 * s)))
    col = blocks(v[:, int(0.02 * w):int(0.98 * w)].T, nb)
    tev, bev = edge_evidence(col, -1), edge_evidence(col, +1)
    r0 = np.arange(int(np.ceil(ya - 0.1 * s)), int(ya + 1.5 * s) + 1)
    r1 = np.arange(int(np.ceil(yb - 1.5 * s)), int(yb + 0.1 * s) + 1)
    r0, r1 = r0[(r0 >= 0) & (r0 < h)], r1[(r1 >= 0) & (r1 < h)]
    if not len(r0) or not len(r1):
        return None
    hh = (r1[None, :] - r0[:, None]) / s
    sc = (tev[r0][:, None] + bev[r1][None, :] - 0.12 * ((hh - FRAME_H_MM) / 0.20) ** 2
          - 0.03 * (((r0 - ya) / s - EDGE_GAP_MM) / 0.25)[:, None] ** 2 - 0.03 * (((yb - r1) / s - EDGE_GAP_MM) / 0.25)[None, :] ** 2)
    i, j = np.unravel_index(int(np.argmax(sc)), sc.shape)
    y0, y1 = int(r0[i]), int(r1[j])

    # ---- along the film: both edges together, one frame width apart
    row = blocks(v[int(y0 + 0.8 * s):int(y1 - 0.8 * s)], nb)
    lev, rev = edge_evidence(row, -1), edge_evidence(row, +1)
    # a strip of bare film over the full height, 0.8 - 3.5 mm wide, with picture on both sides = the gap between two frames: never inside one
    filled = (row > 0.06).mean(axis=0)
    bare = np.concatenate([[False], filled < 0.03, [False]])
    runs = np.flatnonzero(bare[1:] != bare[:-1]).reshape(-1, 2)
    side = max(2, int(round(0.4 * s)))
    gaps = []
    for a, b in runs:
        if 0.8 * s <= b - a <= 3.5 * s and a >= side and b + side <= w:
            q = float(min(filled[a - side:a].mean(), filled[b:b + side].mean()))
            if q > 0.15:
                gaps.append((a, b, q))
    best = None
    for fw in np.arange(int(round(35.0 * s)), int(round(37.0 * s)) + 1):
        if fw >= w:
            break
        xl = np.arange(0, w - fw)
        sc = (lev[xl] + rev[xl + fw] - 0.05 * ((fw / s - FRAME_W_MM) / 0.30) ** 2
              - 0.45 * np.minimum((xl + fw / 2.0 - w / 2.0) / (0.13 * w), 1.5) ** 2)      # people centre the frame: decides when the edges are hardly visible
        for a, b, q in gaps:
            sc = sc - (0.5 + 0.8 * q) * ((xl < a - 0.4 * s) & (xl + fw > b + 0.4 * s))
        q = int(np.argmax(sc))
        if best is None or sc[q] > best[0]:
            best = (float(sc[q]), q, q + int(fw))
    if best is None:
        return None
    _, x0, x1 = best
    conf = float(max(lev[x0], rev[x1]))                          # at least one of the two side edges must really be visible
    if debug is not None:
        debug.update(s=s * step, slope=slope, ev=(float(lev[x0]), float(rev[x1]), float(tev[y0]), float(bev[y1])), conf=conf,
                     w_mm=(x1 - x0) / s, h_mm=(y1 - y0) / s, gaps=((y0 - ya) / s, (yb - y1) / s), between=[(a / w, b / w, q) for a, b, q in gaps])
    # back to the picture's own axes: the largest upright rectangle inside the (slightly turned) frame
    mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    px, py = Minv @ np.array([mx, my, 1.0])
    hw = (x1 - x0) / 2.0 - abs(sa) * (y1 - y0) / 2.0
    hh = (y1 - y0) / 2.0 - abs(sa) * (x1 - x0) / 2.0
    box = [(px - hw) * step, (py - hh) * step, (px + hw) * step, (py + hh) * step]
    box = (int(max(0, round(box[0]))), int(max(0, round(box[1]))), int(min(W, round(box[2]))), int(min(H, round(box[3]))))
    return box, conf >= 0.10


# ----------------------------------------------------------- main job
def _light_and_density(path):
    """steps 1-3: read the scan, white balance on the perforations (bare light source), divide by the film base
    (removes the orange mask), convert to density. Returns the pieces process() and analyze() need."""
    global CS, NOISE_LIN
    raw_warn = None
    if is_raw(path):
        bgr, cs, how, raw_warn = read_raw(path)
        print(f"  camera RAW decoded: {how}")
    else:
        bgr = read_image(path)
        cs = detect_colourspace(path, bgr.dtype)
    CS = cs
    if not cs.is_srgb:
        print(f"  input colour space: {cs.name} (converted to sRGB at the end)")
    maxv = {np.dtype(np.uint8): 255.0, np.dtype(np.uint16): 65535.0}.get(bgr.dtype, 1.0)     # float: 1.0 = full scale
    H, W = bgr.shape[:2]
    rgb = bgr[..., ::-1].astype(np.float32) / maxv
    # zeros mean "below 1 LSB", not infinite density -> floor at half an LSB (float: half a 16-bit LSB)
    lin = cs.decode(np.maximum(rgb, 0.5 / (maxv if maxv > 1.0 else 65535.0))).astype(np.float32)
    if cs.is_linear:                      # linear light: look at it through a display-like curve to find the holes
        ref = max(float(np.percentile(rgb[::16, ::16], 99.9)), 1e-4)       # (the light source = brightest thing)
        gray = cv2.cvtColor(np.power(np.clip(rgb / ref, 0, 1), np.float32(1 / 2.2)), cv2.COLOR_RGB2GRAY)
        NOISE_LIN = estimate_blue_noise(rgb[..., 2], maxv)
        print(f"  blue noise floor (measured): {NOISE_LIN:.5f} of full scale")
    else:
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        NOISE_LIN = None

    global LAST_LIGHT, LAST_LIGHT_CS
    problems = []                         # things the user should look at; printed + summarised
    if raw_warn:
        problems.append(raw_warn)
        print("  WARNING:", raw_warn)

    # --- 1+2. light source (perforations) and film base (rebate between the perforations)
    try:
        comps = find_perforations(gray, H, W)
        perf = np.median(np.array([hole_colour(lin, c) for c in comps]), axis=0)
        if not np.all(np.isfinite(perf)) or perf.min() <= 0:
            raise RuntimeError("perforation colour could not be measured")
        lin_wb = lin / perf.astype(np.float32)    # perforation -> (1,1,1): neutral, = clear light
        base = rebate_base(lin_wb, comps, H)
        if not np.all(np.isfinite(base)) or base.min() <= 0:
            raise RuntimeError("film base colour could not be measured")
        LAST_LIGHT, LAST_LIGHT_CS = (perf, base, comps), cs.name
        print(f"  perforations used: {len(comps)}   WB gain: {perf.max() / perf}")
    except RuntimeError as e:
        if LAST_LIGHT is None or LAST_LIGHT_CS != cs.name:
            raise RuntimeError(f"{e}; no earlier frame in this run to borrow the white balance from")
        perf, base, comps = LAST_LIGHT        # light and film base are the same for the whole roll
        lin_wb = lin / perf.astype(np.float32)
        problems.append(f"{e} -> white balance / film base borrowed from the previous good frame")
        print("  WARNING:", problems[-1])

    # --- 3. transmittance -> density (float32, in place: full frames are big)
    del lin, rgb, gray
    D = lin_wb
    D /= base.astype(np.float32)
    np.clip(D, 1e-3, 8.0, out=D)
    np.log10(D, out=D)
    np.negative(D, out=D)
    if not np.isfinite(D[::16, ::16]).all():
        raise RuntimeError("density contains NaN/inf - nothing written (would be a black image)")
    return bgr, maxv, H, W, D, comps, perf, base, problems


def _frame_box(D, comps, H, W, manual_box, problems):
    """step 4: the picture area"""
    if manual_box is not None:
        box = tuple(manual_box)
        print("  frame box (manual):", box)
    else:
        found = detect_frame(D, comps, H, W)
        if found is not None:
            box, sure = found
            print("  frame box (auto):  ", box, "" if sure else "(position along the film is a guess)")
            if not sure:
                problems.append("frame edges hardly visible, the position along the film is a guess")
                print("  WARNING:", problems[-1])
        else:
            box = (int(W * 0.134), int(H * 0.1215), int(W * 0.872), int(H * 0.878))
            problems.append("frame detection failed, default proportions used (check with --check)")
            print("  WARNING:", problems[-1])
    fx0, fy0, fx1, fy1 = box
    if not (0 <= fx0 < fx1 <= W and 0 <= fy0 < fy1 <= H) or fx1 - fx0 < 400 or fy1 - fy0 < 400:
        raise RuntimeError(f"frame box {box} is not inside the image - use --box x0 y0 x1 y1")
    return box


def process(path, outdir=None, manual_box=None, check=False, name=None):
    global LAST_STATS
    LAST_STATS = {}
    print(f"\n== {path}")
    bgr, maxv, H, W, D, comps, perf, base, problems = _light_and_density(path)
    box = _frame_box(D, comps, H, W, manual_box, problems)
    fx0, fy0, fx1, fy1 = box

    # --- 4b. blue-channel reconstruction (see the long comment above blue_samples). Only done when a noticeable
    # part of the frame has lost its blue; the film model comes from prepare_roll() (all frames of the film)
    # or, when the file is converted on its own, from this frame alone.
    blue_fixed, model, frac_blue = False, None, 0.0
    if FIX_BLUE:
        rawB = bgr[..., 0]
        frac_blue = float((rawB[fy0:fy1:4, fx0:fx1:4] < blue_levels(maxv)[0]).mean())
        if frac_blue > BLUE_MIN_FRAC:
            model = ROLL.get(os.path.abspath(path))
            src = f"{model['n']} frame(s) of this film" if model is not None else "this frame only"
            if model is None:
                model = fit_blue_group([blue_samples(D, rawB, box, float(perf[2]), float(base[2]), maxv)])
            apply_blue_model(D, rawB, model, float(perf[2]), float(base[2]), maxv)
            blue_fixed = True
            print(f"  note: blue lost in {100 * frac_blue:.0f}% of the frame (too dense for the exposure) -> "
                  f"reconstructed, blue/green slope {model['kappa']:.2f} from {src}")
            if frac_blue > 0.25:
                problems.append(f"blue lost in {100 * frac_blue:.0f}% of the frame: the colour of those areas is "
                                "estimated, not measured. For true colour: scan ~2-3 stops brighter for blue "
                                "(bracket so red/green do not clip) and develop the RAW to a wide gamut / "
                                "without black clipping")
                print("  WARNING:", problems[-1])

    # --- 5. per-channel levels inside the frame (subsampled, ignoring clipped pixels)
    inset = 30
    inner = D[fy0 + inset: fy1 - inset: 3, fx0 + inset: fx1 - inset: 3].reshape(-1, 3)
    raw_inner = bgr[fy0 + inset: fy1 - inset: 3, fx0 + inset: fx1 - inset: 3, ::-1].reshape(-1, 3)
    lo, hi = np.zeros(3), np.zeros(3)
    for c in range(3):
        v = inner[:, c] if (blue_fixed and c == 2) else inner[raw_inner[:, c] > 0, c]
        if v.size < 500:                  # channel (almost) completely clipped -> use every pixel
            v = inner[:, c]
        if v.size == 0:
            raise RuntimeError("no pixels inside the frame box")
        lo[c], hi[c] = np.percentile(v, [LOW_PCT, HIGH_PCT])
    if not np.all(np.isfinite(hi - lo)) or (hi - lo).min() < MIN_SPAN:
        raise RuntimeError(f"no usable tonal range inside the frame ({np.round(hi - lo, 3)}): "
                           "blank frame, or the frame box is wrong - nothing written")
    if blue_fixed:
        # the brightest blue values are the ones that were lost, so blue's white point comes from the film's
        # neutral axis (blue follows green with slope kappa) instead of from the reconstructed extremes
        f = min(1.0, frac_blue / 0.2)
        hi[2] = (1 - f) * hi[2] + f * (lo[2] + model["kappa"] * (hi[1] - lo[1]))
    span = hi - lo
    drange = float(span[1]) if blue_fixed else float(np.mean(span))   # tone shape from green: the reliable channel
    Lmin = 10 ** (-drange / GAMMA_NEG)
    kexp = drange / GAMMA_NEG
    lo32, span32 = lo.astype(np.float32), span.astype(np.float32)
    gains = np.array([1.0, 2.0 ** TINT, 2.0 ** BLUE_SHIFT], np.float32)    # user colour shift, in stops (R, G, B)

    M = None if CS.to_srgb is None else CS.to_srgb.T.astype(np.float32)     # input primaries -> sRGB primaries

    def scene_linear(Dx):                 # levels -> scene-linear sRGB light (0 = black, 1 = white point)
        xx = np.clip((Dx - lo32) / span32, 0, 1)      # 0 = shadow, 1 = highlight
        L = np.power(np.float32(10.0), (xx - 1.0) * np.float32(kexp))
        L = (L - Lmin) / (1 - Lmin) * gains
        return L if M is None else np.maximum(L @ M, 0)

    # --- 5b. exposure: a dense/dark frame is lifted so its median lands near mid-grey (never darkened),
    # highlights roll off smoothly (extended Reinhard: white stays white, no clipping of the brightened picture)
    gain = 2.0 ** EXPOSURE
    if AUTO_EXPOSURE:
        Ls = scene_linear(inner)
        Y = 0.2126 * Ls[:, 0] + 0.7152 * Ls[:, 1] + 0.0722 * Ls[:, 2]
        gain *= float(np.clip((TARGET_MID / max(float(np.median(Y)), 1e-4)) ** 0.65, 1.0, 6.0))
        del Ls, Y
    print(f"  exposure: {np.log2(gain):+.1f} stops" + (" (auto)" if AUTO_EXPOSURE else ""))
    LAST_STATS = dict(bits={255.0: 8, 65535.0: 16}.get(float(maxv), 32), space=CS.name, srgb=CS.is_srgb, blue_lost=frac_blue, blue_fixed=blue_fixed,
                      exposure=float(np.log2(gain)), noise=NOISE_LIN)

    # --- 6. levels -> scene-linear -> exposure -> tone curve -> sRGB, in row chunks
    out8 = np.empty((H, W, 3), np.uint8)
    out16 = np.empty((H, W, 3), np.uint16) if maxv != 255.0 else None
    for r in range(0, H, 400):
        L = scene_linear(D[r:r + 400]) * np.float32(gain)
        if gain > 1.0:
            L = L * (1 + L / np.float32(gain * gain)) / (1 + L)
        o = lin_to_srgb(L).astype(np.float32)
        if S_CURVE > 0:
            o = (1 - S_CURVE) * o + S_CURVE * (o * o * (3 - 2 * o))
        if HILITE != 0.0:
            o = o + np.float32(HILITE) * o * o
        if TONE:
            o = tone_shape(o, TONE).astype(np.float32, copy=False)
        if SAT != 1.0:
            g = o.mean(axis=2, keepdims=True)
            o = g + (o - g) * SAT
        o = np.clip(o, 0, 1)[..., ::-1]                          # RGB -> BGR for cv2
        out8[r:r + 400] = (o * 255 + 0.5).astype(np.uint8)
        if out16 is not None:
            out16[r:r + 400] = (o * 65535 + 0.5).astype(np.uint16)
    del D, bgr
    if out16 is None:
        out8 = chroma_denoise(out8)

    # --- 7. save
    stem = name or os.path.splitext(os.path.basename(path))[0]        # name: used by the Lightroom plug-in (temp file names are not the photo's)
    folder = outdir or os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    sl = (slice(fy0 + CROP_INSET, fy1 - CROP_INSET), slice(fx0 + CROP_INSET, fx1 - CROP_INSET))
    p_full = os.path.join(folder, f"{stem}_positive_full.jpg")
    p_crop = os.path.join(folder, f"{stem}_positive_crop.jpg")
    mean_level = float(out8[sl][::8, ::8].mean())
    if mean_level < 20:
        problems.append(f"result is very dark (average {mean_level:.0f} of 255) - check this frame")
        print("  WARNING:", problems[-1])
    write_image(p_full, out8)
    write_image(p_crop, np.ascontiguousarray(out8[sl]))
    saved = [p_crop, p_full]
    if out16 is not None:
        p16 = os.path.join(folder, f"{stem}_positive_crop_16bit.tif")
        write_image(p16, np.ascontiguousarray(out16[sl]))
        saved.append(p16)
    if check:
        prev = cv2.resize(out8, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA)
        cv2.rectangle(prev, (fx0 // 4, fy0 // 4), (fx1 // 4, fy1 // 4), (0, 255, 0), 2)
        for _, x, y, w, h in comps:
            cv2.rectangle(prev, (x // 4, y // 4), ((x + w) // 4, (y + h) // 4), (255, 0, 255), 1)
        pc = os.path.join(folder, f"{stem}_check.jpg")
        write_image(pc, prev, 85)
        saved.append(pc)
    for s in saved:
        print("  saved:", s)
    del out8, out16
    gc.collect()
    return problems


def is_result(path):
    n = os.path.basename(path).lower()
    return "_positive_" in n or n.endswith("_check.jpg")


def expand(patterns):
    files = []
    for p in patterns:
        hits = sorted(glob.glob(p))
        files.extend(hits if hits else [p])
    keep = []
    for f in files:
        if is_result(f):
            print(f"skipped (looks like an output of this script): {f}")
        elif f not in keep:
            keep.append(f)
    return keep


# ======================================================================================================
# Lightroom "develop settings" mode (Negative-Lab-Pro style)
#   Lightroom hands over a SMALL neutral wide-gamut render of the RAW (the plug-in does this itself, nothing to export).
#   Everything the conversion does to a pixel is a function of that pixel's own channel (levels -> density curve ->
#   exposure roll-off -> S-curve), so it can be written as three point curves (R, G, B) for Lightroom's tone curve,
#   plus a crop for the frame. The RAW stays a RAW; nothing is rendered here.
#   Not expressible that way (and therefore absent in this mode): the blue-channel reconstruction (it uses the
#   other channels) and the saturation (approximated by Lightroom's own slider).
# ======================================================================================================
def _axis_funcs(name):
    """curve axis of Lightroom's tone curve (Melissa RGB = ProPhoto primaries with an sRGB tone curve) -> (to linear, from linear)"""
    if name == "srgb":
        return srgb_to_lin, lin_to_srgb
    g = {"g22": 2.2, "g18": 1.8, "g24": 2.4, "lin": 1.0}[name]
    return (lambda u: np.power(np.clip(u, 0, 1), g)), (lambda L: np.power(np.clip(L, 0, 1), 1.0 / g))


# ---- white balance on the film base (what the eyedropper on the orange rebate does, without the eyedropper: the SDK has none)
# Lightroom multiplies the camera's channels with the white balance BEFORE it mixes them (camera matrix) and applies the profile's tone curve.
# Photographed with a daylight white balance, the blue of an orange-masked negative sits near the bottom: the matrix subtracts red and green
# from it and the curve's toe presses it to 0. What is gone cannot be brought back by curves afterwards -> blue / lavender highlights and a
# yellow-green rest. With the film base rendered neutral (and not too dark) all three channels use the same, well-behaved part of the scale.
# Temperature / Tint are found by trying: render, measure the bare film between the holes, correct (2-3 small renders for the first photo of
# a roll, none for the next ones, which start with the roll's values).
WB_START = (2800.0, 15.0, 1.0)                  # Temperature, Tint, Exposure: typical for a camera-scanned orange mask
WB_BASE_LEVEL = 0.24                            # linear green level the film base should be rendered at
WB_EV = (0.0, 2.0)
WB_EV_STRAIGHT = (-1.5, 4.0)                    # straight-line camera profile: no curve lifts the film base, so more exposure is needed
_WB_J0 = np.array([[-0.0095, -0.0120],          # d ln(R/B)            / d mired, d tint
                   [-0.0030, -0.0105]])         # d ln(G / sqrt(R B))  / d mired, d tint


def wb_residual(rgb):
    r, g, b = np.maximum(np.asarray(rgb, np.float64), 1e-6)
    return np.array([np.log(r / b), np.log(g / np.sqrt(r * b))])


def wb_state(temp, tint, ev, rgb, loose=False, straight=False):
    """is the film base neutral and bright enough? loose: the limits for a photo that starts with the values of its roll (one value for the
    whole roll is worth more than a perfect one for each photo: the remaining difference is taken out with the film base anyway)"""
    r = np.abs(wb_residual(rgb))
    g = float(rgb[1])
    lim = (0.22, 0.16) if loose else (0.07, 0.06)
    lo, hi = (0.11, 0.45) if loose else (0.17, 0.34)
    evs = WB_EV_STRAIGHT if straight else WB_EV
    level = (g >= lo or ev >= evs[1] - 1e-6) and (g <= hi or ev <= evs[0] + 1e-6)
    return bool(r[0] <= lim[0] and r[1] <= lim[1] and level)


WB_TOP = (0.70, 0.95)                           # a channel above this (usual profile, straight line) is pressed by the curve or cut off: no measurement


def wb_next(hist, straight=False):
    """hist: [(temp, tint, ev, (r, g, b)), ...] of the renders made so far (newest last) -> the next (temp, tint, ev) to try.
    Newton steps on (mired, tint) with a Jacobian that is corrected by every render (Broyden). Cameras and lamps differ: the film base can start far
    from grey. So the profile's curve is taken out of the measured colours first, renders with a pressed or cut-off channel do not count (as long as
    there is a better one), and every render that brought nothing halves the next step from the best one."""
    top = WB_TOP[1 if straight else 0]
    at = [i for i, h in enumerate(hist) if max(h[3]) < top and min(h[3]) > 1e-3] or [len(hist) - 1]
    J = _WB_J0 / 1.4                                              # (measured through the usual profiles' curve, which makes every difference about 1.4 times larger)
    pts = [(np.array([1e6 / hist[i][0], hist[i][1]]), wb_residual(render_to_light(np.asarray(hist[i][3], np.float64), not straight))) for i in at]
    for (x0, r0), (x1, r1) in zip(pts[:-1], pts[1:]):
        dx, dr = x1 - x0, r1 - r0
        n = float(dx @ dx)
        if n > 4.0:
            J2 = J + np.outer(dr - J @ dx, dx) / n
            if J2[0, 0] < -0.002 and J2[1, 1] < -0.002 and np.linalg.det(J2) > 2e-5:       # (keeps its sense of direction)
                J = J2
    best = int(np.argmin([float(np.abs(r).sum()) for _, r in pts]))
    x, r = pts[best]
    d = np.clip(np.linalg.solve(J, -r), [-160.0, -45.0], [160.0, 45.0]) * 0.5 ** (len(hist) - 1 - at[best])
    temp = float(np.clip(1e6 / np.clip(x[0] + d[0], 20.0, 500.0), 2000.0, 50000.0))
    tint = float(np.clip(x[1] + d[1], -150.0, 150.0))
    ev, g = hist[at[best]][2], max(float(hist[at[best]][3][1]), 1e-4)
    ev = float(np.clip(ev + np.log2(WB_BASE_LEVEL / g) / (1.0 if straight else 1.4), *(WB_EV_STRAIGHT if straight else WB_EV)))
    return float(round(temp)), float(round(tint)), round(ev * 20) / 20.0


def measure_base(path):
    """linear colour the film base (between the perforations) has in this render"""
    global LAST_LIGHT
    LAST_LIGHT = None                                             # never borrowed: it has to be this render's own
    perf, base = _light_and_density(path)[6:8]
    return np.asarray(perf, np.float64) * np.asarray(base, np.float64)


# ---- the tone curve of the camera profile
# Lightroom's standard profiles put an S-shaped tone curve (and a small black subtraction) on the picture before anything we can read. Film
# density is a property of LIGHT, so densities taken from such a render are wrong by the slope of that curve: too much contrast in the middle,
# highlights of the scene (the dark end of the negative) squeezed. A straight-line camera profile would avoid it, but would have to be made and
# installed for every camera; undoing the curve in the calculation does the same for the tones. The curve was measured by comparing a real
# Lightroom render (Adobe Standard / Adobe Color) with the RAW behind it; (light, rendered value), both linear.
_PROFILE_CURVE = ((0.0035, 0.0), (0.0062, 0.0036), (0.0075, 0.0049), (0.0102, 0.0080), (0.0133, 0.0122), (0.0184, 0.0228), (0.0235, 0.0361), (0.0307, 0.0566),
                  (0.0495, 0.1130), (0.0811, 0.2455), (0.0970, 0.3076), (0.1700, 0.5400), (0.3040, 0.8080), (0.6680, 0.9600), (1.0, 1.0))
UNDO_PROFILE_CURVE = True                       # (off for profiles that are straight already: job option undo=0)


def _profile_table():
    xk, yk = np.array(_PROFILE_CURVE).T
    u = np.linspace(0.0, 1.0, 4097)               # square-root axis: the dark end needs the resolution
    v = _spline_eval(np.sqrt(xk), np.sqrt(yk), np.linspace(np.sqrt(xk[0]), 1.0, 4097), "pchip")
    return np.linspace(np.sqrt(xk[0]), 1.0, 4097), np.maximum.accumulate(np.clip(v, 0, 1) + 1e-9 * u)


def render_to_light(y, undo=True):
    """rendered value (linear) -> light on the sensor (linear), the profile's tone curve undone"""
    if not undo:
        return y
    a, b = _PROFILE_TAB
    return np.interp(np.sqrt(np.maximum(y, 0.0)), b, a) ** 2


def light_to_render(x, undo=True):
    if not undo:
        return x
    a, b = _PROFILE_TAB
    return np.interp(np.sqrt(np.maximum(x, 0.0)), a, b) ** 2


LOST_D = 2.6                                    # a density above this (relative to the film base) in a render is the bottom of the scale, not a measurement


# ---- levels, neutral axis and tone curve of a frame
# Every channel is stretched between its own two ends (measured on a strongly reduced copy of the frame, so that dust, scratches and grain do not
# count), a small bend puts the greyish part of the picture on grey, and one common tone curve follows.
# Still a function of each channel alone, i.e. it can be written as three Lightroom point curves.
LEVEL_PCT = (0.6, 99.5)                         # thin end (shadows), dense end (highlights), % of the reduced frame
LEVEL_PX, LEVEL_EDGE = 120, 0.04                # width of the reduced frame, part left out at each side (rebate, light leaks)
LEVEL_SPAN = 0.15                               # a flatter frame is not stretched further than this
NEUTRAL_MEAN, NEUTRAL_GREY, NEUTRAL_WIDTH, NEUTRAL_LIMIT = 0.05, 1.2, 0.12, 0.12
TYPICAL_SLOPE = (0.94, 1.0, 1.22)               # density range of the channels compared with green (median of the same pictures)
LR_GAMMA0, LR_SCURVE0 = 0.85, 0.12              # slider positions that leave the tone curve as it is
LR_LIFT = (0.09, 0.15)                          # "automatic exposure": target median, strength (dark pictures only, gentle)
_TONE_U = np.arange(27) * 0.05 - 0.15
_TONE_V = np.array([0.0479, 0.0479, 0.0479, 0.0497, 0.0768, 0.1308, 0.1871, 0.2423, 0.2951, 0.3490, 0.4025, 0.4570, 0.5111, 0.5645, 0.6162, 0.6680, 0.7166,
                    0.7618, 0.8024, 0.8399, 0.8744, 0.9060, 0.9368, 0.9644, 0.9820, 0.9887, 0.9892])      # sRGB-encoded, ProPhoto primaries


def tone_curve(u):
    """position between the two ends of the channel (0 = shadows, 1 = highlights) -> display-referred value 0..1"""
    return np.interp(u, _TONE_GRID, _TONE_TAB)


def _contrast_map(drange, gamma, scurve):
    """the contrast sliders (gamma, S-curve) as a change of the position u; None when they stand at their start values"""
    if abs(gamma - LR_GAMMA0) < 1e-6 and abs(scurve - LR_SCURVE0) < 1e-6:
        return None
    g = np.linspace(0.0, 1.0, 1025)

    def f(gm, s):
        low = 10 ** (-drange / gm)
        o = lin_to_srgb((10.0 ** ((g - 1.0) * drange / gm) - low) / (1 - low))
        return (1 - s) * o + s * (o * o * (3 - 2 * o))
    return g, np.interp(f(gamma, scurve), f(LR_GAMMA0, LR_SCURVE0), g)


def frame_cells(D, lost_d):
    """the frame without its edges, reduced in linear light -> densities (n, 3), part of each cell that is lost (n, 3)"""
    h, w = D.shape[:2]
    i, j = int(LEVEL_EDGE * h), int(LEVEL_EDGE * w)
    part = np.ascontiguousarray(D[i:h - i, j:w - j])
    size = (LEVEL_PX, max(8, int(round(LEVEL_PX * part.shape[0] / part.shape[1]))))
    small = cv2.resize(np.power(np.float32(10.0), -part), size, interpolation=cv2.INTER_AREA)
    lost = cv2.resize((part >= (np.asarray(lost_d) - 1e-3).astype(np.float32)).astype(np.float32), size, interpolation=cv2.INTER_AREA)
    d = -np.log10(np.clip(small, 1e-3, 8.0)).reshape(-1, 3)
    lost = lost.reshape(-1, 3)
    beside = d.max(axis=1) < -0.12                                 # brighter than bare film: no film there
    if 0.002 < beside.mean() < 0.6:
        d, lost = d[~beside], lost[~beside]
    return d.astype(np.float32), lost.astype(np.float32)


def frame_levels(d, lost, lost_d, wclip=0.0, bclip=0.0):
    """-> lo, hi, bend per channel, what lost areas become. A channel whose dense end is lost (pressed to 0 in the render) gets its white point
    from the part that is still there, compared with green."""
    d, gone = np.asarray(d, np.float64), np.asarray(lost, np.float64) > 0.2
    p = (float(np.clip(LEVEL_PCT[0] + bclip, 0, 45)), float(np.clip(LEVEL_PCT[1] - wclip, 55, 100)))
    lo, hi = np.percentile(d, p, axis=0)
    part = gone.mean(axis=0)
    qs = np.arange(30.0, 99.6, 2.5)
    P = np.percentile(d, qs, axis=0)
    for c in (0, 2):
        if part[c] > 0.004 and part[1] < 0.2 and hi[1] - lo[1] > 0.1:
            ok = (qs < 100.0 * (1.0 - part[c]) - 1.0) & (P[:, 1] - lo[1] > 0.25 * (hi[1] - lo[1]))
            k = float(np.median(((P[ok, c] - lo[c]) / (P[ok, 1] - lo[1]))[-6:])) if ok.any() else TYPICAL_SLOPE[c]
            f = min(1.0, float(part[c]) / 0.6)                        # the more is gone, the less the rest can tell
            hi[c] = lo[c] + ((1 - f) * float(np.clip(k, 0.6, 1.7)) + f * TYPICAL_SLOPE[c]) * (hi[1] - lo[1])
    if not np.all(np.isfinite(hi - lo)) or hi[1] - lo[1] < 0.4 * MIN_SPAN:
        raise RuntimeError(f"no usable tonal range inside the frame ({np.round(hi - lo, 3)})")
    hi = np.maximum(hi, lo + LEVEL_SPAN)                          # (a nearly black or foggy picture stays one)
    u = np.clip((d - lo) / (hi - lo), 0, 1)
    whole = ~gone.any(axis=1)
    v = u[whole] if whole.sum() >= 200 else u
    m = v.mean(axis=0)
    wt = np.exp(-(np.ptp(v, axis=1) / NEUTRAL_WIDTH) ** 2) + 1e-6
    g = (v * wt[:, None]).sum(axis=0) / wt.sum()
    bend = NEUTRAL_MEAN * (m.mean() - m) + NEUTRAL_GREY * (g.mean() - g)
    bend = NEUTRAL_LIMIT * np.tanh(bend / NEUTRAL_LIMIT) * (1.0 - float(gone.any(axis=1).mean()))
    u = u + bend * 4 * u * (1 - u)
    fill = np.full(3, np.nan)                                       # position the lost pixels of a channel get: that of the other channels there
    for c in range(3):
        if part[c] > 0.002:
            other = [k for k in range(3) if k != c and part[k] < 0.5 * part[c]]
            if other:
                fill[c] = float(u[gone[:, c]][:, other].mean())
    return lo, hi, bend, fill


def lr_analyse(path, manual_box=None, inset_frac=0.005, undo=None):
    """small neutral render from Lightroom -> everything the curves are built from (a dict that can be saved)."""
    global INPUT_SPACE
    bgr, maxv, H, W, D, comps, perf, base, problems = _light_and_density(path)
    box = _frame_box(D, comps, H, W, manual_box, problems)
    fx0, fy0, fx1, fy1 = box
    blue_lost = D[fy0:fy1:7, fx0:fx1:7, 2] >= 2.9                   # blue that sits at the bottom of the scale (0 or next to it): its colour is lost
    undo = bool(UNDO_PROFILE_CURVE if undo is None else undo)
    if float((np.asarray(perf, np.float64) * np.asarray(base, np.float64)).min()) < 0.0015:      # the bare film itself is black: fogged film, nothing to measure against
        raise RuntimeError("no usable tonal range inside the frame (the film base is black)")
    lost_d = np.full(3, LOST_D)                                   # densities from here on are "lost", not measured
    if undo:                                                      # (the frame is searched before this: its limits were set on the densities as rendered)
        light = np.asarray(perf, np.float64) * np.asarray(base, np.float64)
        light2 = render_to_light(light)
        grid = np.linspace(-1.0, 3.2, 16385)
        idx = np.clip((D + np.float32(1.0)) * np.float32(16384 / 4.2) + np.float32(0.5), 0, 16384).astype(np.int32)
        D2 = np.empty_like(D)
        for c in range(3):
            tab = -np.log10(np.clip(render_to_light(np.power(10.0, -grid) * light[c]) / light2[c], 1e-3, 8.0))
            lost_d[c] = float(np.interp(LOST_D, grid, tab))
            tab = np.minimum(tab, lost_d[c])                       # nothing measured beyond: "at least this dense"
            D2[..., c] = np.take(tab.astype(np.float32), idx[..., c])
        D = D2
        perf = render_to_light(np.asarray(perf, np.float64))
        base = light2 / perf
    inset = max(4, int(round(0.005 * W)))
    inner = D[fy0 + inset: fy1 - inset: 2, fx0 + inset: fx1 - inset: 2].reshape(-1, 3)
    raw_inner = bgr[fy0 + inset: fy1 - inset: 2, fx0 + inset: fx1 - inset: 2, ::-1].reshape(-1, 3)
    beside = inner.max(axis=1) < -0.15                            # clearly brighter than bare film: no film there (the cut end of a roll, a tear)
    if 0.002 < beside.mean() < 0.6:
        inner, raw_inner = inner[~beside], raw_inner[~beside]
    lo, hi = np.zeros(3), np.zeros(3)
    for c in range(3):
        v = inner[raw_inner[:, c] > 0, c]
        if v.size < 500:
            v = inner[:, c]
        if v.size == 0:
            raise RuntimeError("no pixels inside the frame box")
        lo[c], hi[c] = np.percentile(v, [LOW_PCT, HIGH_PCT])
    cells, cells_lost = frame_cells(D[fy0:fy1, fx0:fx1], lost_d)
    there = cells_lost.mean(axis=0) < 0.5                         # (a channel that is mostly lost says nothing; the plug-in renders again, brighter)
    if not np.all(np.isfinite(hi - lo)) or (hi - lo)[there if there.any() else slice(0, 2)].min() < MIN_SPAN:
        raise RuntimeError(f"no usable tonal range inside the frame ({np.round(hi - lo, 3)})")
    frame_levels(cells, cells_lost, lost_d)                       # (raises when there is nothing to stretch)
    zeros = float(blue_lost.mean())
    if len(inner) > 40000:
        inner = inner[_even_subset(len(inner), 40000)]
    def copy(px):                                                 # copy of the whole render (density) for the plug-in's preview
        k = px / max(H, W)
        return cv2.resize(D, (max(1, int(round(W * k))), max(1, int(round(H * k)))), interpolation=cv2.INTER_AREA) if k < 1.0 else D
    prevD, prevDbig = copy(1200.0), copy(2400.0)                   # for the picture in the panel / for the enlarged view
    return dict(perf=np.asarray(perf, np.float64), base=np.asarray(base, np.float64), prevD=np.asarray(prevD, np.float16),
                prevDbig=np.asarray(prevDbig, np.float16),
                inner=inner.astype(np.float32), to_srgb=(np.eye(3) if CS.to_srgb is None else np.asarray(CS.to_srgb, np.float64)),
                box=np.array([fx0 / W, fy0 / H, fx1 / W, fy1 / H]), size=np.array([W, H]), inset_frac=float(inset_frac),
                blue_zero=zeros, undo=np.array(undo), lost_d=lost_d, cells=cells, cells_lost=cells_lost, space=np.array(CS.name), problems=np.array(problems, dtype=str))


def _spline_eval(xk, yk, xq, kind):
    """interpolators Lightroom might use between the control points: 'linear' | 'cubic' (natural spline) | 'pchip'-like"""
    xk, yk = np.asarray(xk, float), np.asarray(yk, float)
    if kind == "linear" or len(xk) < 3:
        return np.interp(xq, xk, yk)
    n = len(xk)
    h = np.diff(xk)
    if kind == "pchip":                    # monotone-preserving cubic (Fritsch-Carlson)
        d = np.diff(yk) / h
        m = np.zeros(n)
        for i in range(1, n - 1):
            m[i] = 0.0 if d[i - 1] * d[i] <= 0 else 2 * d[i - 1] * d[i] / (d[i - 1] + d[i])
        m[0], m[-1] = d[0], d[-1]
        i = np.clip(np.searchsorted(xk, xq, side="right") - 1, 0, n - 2)
        t = (xq - xk[i]) / h[i]
        h00, h10, h01, h11 = 2 * t**3 - 3 * t**2 + 1, t**3 - 2 * t**2 + t, -2 * t**3 + 3 * t**2, t**3 - t**2
        return h00 * yk[i] + h10 * h[i] * m[i] + h01 * yk[i + 1] + h11 * h[i] * m[i + 1]
    A = np.zeros((n, n)); r = np.zeros(n)                       # natural cubic spline
    A[0, 0] = A[-1, -1] = 1.0
    for i in range(1, n - 1):
        A[i, i - 1], A[i, i], A[i, i + 1] = h[i - 1], 2 * (h[i - 1] + h[i]), h[i]
        r[i] = 3 * ((yk[i + 1] - yk[i]) / h[i] - (yk[i] - yk[i - 1]) / h[i - 1])
    cc = np.linalg.solve(A, r)
    bb = np.diff(yk) / h - h * (2 * cc[:-1] + cc[1:]) / 3
    dd = np.diff(cc) / (3 * h)
    i = np.clip(np.searchsorted(xk, xq, side="right") - 1, 0, n - 2)
    dx = xq - xk[i]
    return yk[i] + bb[i] * dx + cc[i] * dx**2 + dd[i] * dx**3


def _pick_points(yfun, tol=1.0, max_pts=48, used=None):
    """control points (integer x on the 0..255 axis) so that linear AND cubic interpolation both stay within tol levels
    wherever the picture has pixels (used: boolean mask over xs, see lr_curves)"""
    xs = np.arange(0, 255.01, 0.25)
    yt = yfun(xs / 255.0)
    nodes = [0, 255]
    err = 0.0
    while True:
        xk = np.array(sorted(nodes), float)
        yk = np.round(yfun(xk / 255.0))                       # Lightroom stores whole numbers
        e = np.maximum(np.abs(np.clip(_spline_eval(xk, yk, xs, "linear"), 0, 255) - yt),
                       np.abs(np.clip(_spline_eval(xk, yk, xs, "cubic"), 0, 255) - yt))      # Lightroom clips the result to 0..255
        if used is not None:
            e = np.where(used, e, 0.0)
        err = float(e.max())
        if err <= tol or len(nodes) >= max_pts:
            break
        cand = int(round(xs[int(np.argmax(e))]))
        if cand in nodes:                                    # already a node: the error is rounding; take the next worst
            e2 = e.copy()
            for n_ in nodes:
                e2[np.abs(xs - n_) < 0.5] = -1
            cand = int(round(xs[int(np.argmax(e2))]))
            if cand in nodes:
                break
        nodes.append(cand)
    pts = []
    for x, y in zip(xk, yk):
        pts += [int(x), int(np.clip(y, 0, 255))]
    return pts, err


def lr_curves(cache, gamma=None, scurve=None, exposure=None, blue=None, tint=None, autoexp=None, axis="srgb", tol=1.0, hilite=None, tone=None, border=None, wclip=0.0, bclip=0.0):
    """the three point curves (lists x0,y0,x1,y1,... on 0..255) + info, from an analysis (lr_analyse) and the look parameters"""
    gamma = GAMMA_NEG if gamma is None else gamma
    scurve = S_CURVE if scurve is None else scurve
    hilite = HILITE if hilite is None else hilite
    tone = TONE if tone is None else tone
    exposure = EXPOSURE if exposure is None else exposure
    blue = BLUE_SHIFT if blue is None else blue
    tint = TINT if tint is None else tint
    autoexp = AUTO_EXPOSURE if autoexp is None else autoexp
    to_lin, from_lin = _axis_funcs(axis)
    perf, base = cache["perf"], cache["base"]
    undo = bool(cache["undo"]) if "undo" in cache else False
    lost_d = np.asarray(cache["lost_d"], np.float64) if "lost_d" in cache else np.full(3, LOST_D)
    Dn_all = cache["inner"].astype(np.float64)
    if "cells" in cache:
        cells, cells_lost = cache["cells"], cache["cells_lost"]
    else:                                     # an analysis kept by an older version
        cells = Dn_all
        cells_lost = (cells >= lost_d - 1e-3).astype(np.float32)
    try:
        lo, hi, bend, fill = frame_levels(cells, cells_lost, lost_d, wclip, bclip)        # clip more (or less) of the ends: % of the picture
    except RuntimeError:
        if wclip or bclip:
            raise RuntimeError("the white / black clip values leave no tonal range")
        raise
    span = hi - lo
    cmap = _contrast_map(float(np.mean(span)), gamma, scurve)
    gains = np.array([1.0, 2.0 ** tint, 2.0 ** blue])
    M = np.asarray(cache["to_srgb"], np.float64).T

    def density(Lin, c):                      # same as _light_and_density: white balance, film base, -log10, clip
        T = np.clip(render_to_light(Lin, undo) / perf[c] / base[c], 1e-3, 8.0)
        return -np.log10(T)

    def light(Dx, c):                         # density of one channel -> scene light, before exposure
        u = (Dx - lo[c]) / span[c]
        x = np.clip(u, 0, 1)
        u = u + bend[c] * 4 * x * (1 - x)
        if np.isfinite(fill[c]):              # the bottom of the render: no measurement, so it takes the tone of the other channels (= grey)
            x1 = min(max((lost_d[c] - lo[c]) / span[c], 0.0), 1.0)
            up = fill[c] - (x1 + bend[c] * 4 * x1 * (1 - x1))
            t = np.clip((Dx - (lost_d[c] - 0.2)) / 0.19, 0, 1)
            u = u + max(up, 0.0) * t * t * (3 - 2 * t)
        if cmap is not None:
            u = np.where((u > 0) & (u < 1), np.interp(u, *cmap), u)
        return srgb_to_lin(tone_curve(u)) * gains[c]

    gain = 2.0 ** exposure
    if autoexp:                               # a very dark picture is lifted a little; a night scene stays a night scene
        Ls = np.maximum(np.stack([light(np.asarray(cells[:, c], np.float64), c) for c in range(3)], axis=1) @ M, 0)
        Y = 0.2126 * Ls[:, 0] + 0.7152 * Ls[:, 1] + 0.0722 * Ls[:, 2]
        gain *= float(np.clip((LR_LIFT[0] / max(float(np.median(Y)), 1e-4)) ** LR_LIFT[1], 1.0, 2.0))

    def finish(L, c=None):                    # exposure roll-off, highlights, tone shaping -> 0..1 on the curve axis
        L = L * gain
        if gain > 1.0:
            L = L * (1 + L / (gain * gain)) / (1 + L)
        o = from_lin(L)
        if hilite != 0.0:
            o = o + hilite * o * o
        if tone:
            o = tone_shape(o, tone, c)
        return np.clip(o, 0, 1)

    curves, errs = {}, []
    xs_grid = np.arange(0, 255.01, 0.25)
    for c, key in enumerate("RGB"):
        # where on the curve axis does this channel have pixels? (not the lost ones)
        ok = Dn_all[:, c] < lost_d[c] - 1e-3
        Lin_s = light_to_render(np.power(10.0, -Dn_all[ok, c]) * perf[c] * base[c], undo)
        u_s = from_lin(np.clip(Lin_s, 0, 1)) * 255.0
        cnt, _ = np.histogram(u_s, bins=np.arange(-0.125, 255.5, 0.25))
        used = np.convolve(cnt >= max(3, 0.0002 * len(u_s)), np.ones(5, bool), mode="same")[:len(xs_grid)]

        def yfun(uu, c=c):
            Lin = to_lin(np.asarray(uu, float))
            return finish(light(density(Lin, c), c), c) * 255.0
        pts, e = _pick_points(yfun, tol, used=used)
        curves[key] = pts
        errs.append(e)
    fx0, fy0, fx1, fy1 = [float(v) for v in cache["box"]]
    W, H = [float(v) for v in cache["size"]]
    ins = float(cache["inset_frac"]) if border is None else max(0.0, float(border)) / 100.0
    crop = (fx0 + ins, fy0 + ins * W / H, fx1 - ins, fy1 - ins * W / H)           # left, top, right, bottom (0..1)
    return dict(curves=curves, crop=crop, gain_stops=float(np.log2(gain)), fit_error=max(errs), points=[len(curves[k]) // 2 for k in "RGB"],
                lo=lo, hi=hi, bend=bend, fill=fill)


def lr_simulate(rgb_render_lin, curves, axis="srgb", kind="cubic"):
    """what Lightroom does with the curves: linear light of the render -> curve axis -> point curve -> linear light.
    rgb_render_lin: (...,3) linear light in the render's primaries. Returns linear light in the same primaries."""
    to_lin, from_lin = _axis_funcs(axis)
    out = np.empty_like(rgb_render_lin, dtype=np.float64)
    for c, key in enumerate("RGB"):
        pts = np.array(curves[key], float).reshape(-1, 2)
        u = from_lin(np.clip(rgb_render_lin[..., c], 0, 1)) * 255.0
        y = np.clip(_spline_eval(pts[:, 0], pts[:, 1], u.ravel(), kind), 0, 255).reshape(u.shape) / 255.0
        out[..., c] = to_lin(y)
    return out


def lr_identify(render0_lin, render1_lin, curves, subsample=7):
    """Lightroom's real result (render1) vs what each assumption about its tone-curve axis / interpolation predicts.
    Returns (best_axis, best_kind, {(axis, kind): mean abs error in 8-bit levels of the curve axis})."""
    a = render0_lin[::subsample, ::subsample].reshape(-1, 3)
    b = render1_lin[::subsample, ::subsample].reshape(-1, 3)
    table = {}
    for axis in ("srgb", "g22", "g18", "g24", "lin"):
        _, from_lin = _axis_funcs(axis)
        for kind in ("cubic", "linear", "pchip"):
            sim = lr_simulate(a, curves, axis, kind)
            table[(axis, kind)] = float(np.mean(np.abs(from_lin(np.clip(sim, 0, 1)) - from_lin(np.clip(b, 0, 1)))) * 255.0)
    best = min(table, key=table.get)
    return best[0], best[1], table


def _page_size(w, h, canvas, rot=0, upright=None):
    """how a picture of w x h is shown -> size of the page, size of the picture on it (both after turning), quarter turns clockwise.
    `upright`: a second canvas for pictures that stand upright after turning - so that they get no bars left and right.
    A picture that has nearly the shape of its canvas (within 2.5 %; a frame cut out of the film is never exactly 3:2) fills it completely."""
    k90 = (int(round(rot / 90.0)) % 4)
    if k90 % 2:
        w, h = h, w
    cw, ch = upright if (upright and h > w) else canvas
    if upright and abs((w / h) / (cw / ch) - 1.0) <= 0.025:
        return (cw, ch), (cw, ch), k90
    k = min(cw / w, ch / h)
    return (cw, ch), (max(1, int(round(w * k))), max(1, int(round(h * k)))), k90


def _canvas_page(img, canvas, rot=0, upright=None):
    """uint8 BGR picture -> turned clockwise by rot (0 / 90 / 180 / 270 degrees) -> fitted into a canvas (see _page_size)."""
    h, w = img.shape[:2]
    (cw, ch), (nw, nh), k90 = _page_size(w, h, canvas, rot, upright)
    if k90:
        img = np.ascontiguousarray(np.rot90(img, k=-k90))          # np.rot90 turns counter-clockwise for positive k
    if img.shape[:2] != (nh, nw):
        img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA if nw < img.shape[1] else cv2.INTER_LINEAR)
    if (nw, nh) == (cw, ch):
        return img
    page = np.full((ch, cw, 3), 38, np.uint8)
    x, y = (cw - nw) // 2, (ch - nh) // 2
    page[y:y + nh, x:x + nw] = img
    return page


def view_image(src, canvas=(520, 340), rot=0, upright=None):
    """any picture file (e.g. Lightroom's own render) turned and fitted the same way as the panel's preview. uint8 BGR page."""
    img = read_image(src)
    if img.dtype != np.uint8:
        mx = 65535.0 if img.dtype == np.uint16 else 1.0
        img = (np.clip(img.astype(np.float32) / mx, 0, 1) * 255 + 0.5).astype(np.uint8)
    return _canvas_page(img, canvas, rot, upright)


_SRGB_TABLE = lin_to_srgb(np.linspace(0.0, 1.0, 65536)).astype(np.float32)
_PROFILE_TAB = _profile_table()
_TONE_GRID = np.linspace(_TONE_U[0], _TONE_U[-1], 2601)
_TONE_TAB = _spline_eval(_TONE_U, _TONE_V, _TONE_GRID, "pchip")


def lr_preview(cache, res, axis="srgb", kind="cubic", sat=1.0, use_crop=True, canvas=(520, 340), rot=0, upright=None):
    """what the picture will look like once Lightroom applies the curves: the kept small render -> curves (as Lightroom
    evaluates them) -> sRGB for the screen, cropped to the frame, fitted into a canvas (see _page_size). Returns uint8 BGR."""
    if "prevD" not in cache:
        raise RuntimeError("this analysis has no preview data (made by an older version) - convert the photo again")
    # the copy of the render that has enough pixels for this canvas (the frame is about 3/4 of the render's width)
    longest = max(canvas + (upright or ()))
    key = "prevDbig" if ("prevDbig" in cache and longest > 0.75 * max(cache["prevD"].shape[:2])) else "prevD"
    h, w = cache[key].shape[:2]
    x0, y0, x1, y1 = 0, 0, w, h
    if use_crop:                                                  # cut first: only the pixels that are shown are calculated
        l, t, r, b = res["crop"]
        a0, a1 = int(round(max(0.0, l) * w)), int(round(min(1.0, r) * w))
        b0, b1 = int(round(max(0.0, t) * h)), int(round(min(1.0, b) * h))
        if a1 - a0 >= 8 and b1 - b0 >= 8:
            x0, y0, x1, y1 = a0, b0, a1, b1
    _, (nw, nh), k90 = _page_size(x1 - x0, y1 - y0, canvas, rot, upright)
    if k90 % 2:
        nw, nh = nh, nw
    want = (key, x0, y0, x1, y1, nw, nh)
    kept = cache.setdefault("_small", {})                         # no more pixels than the window shows; kept, only the curves change with a slider
    if want not in kept:
        Dm = np.asarray(cache[key][y0:y1, x0:x1], np.float32)
        if nw < x1 - x0 and nh < y1 - y0:
            Dm = cv2.resize(Dm, (nw, nh), interpolation=cv2.INTER_AREA)
        while len(kept) > 1:                                      # (two sizes: the picture and the small pictures of the presets)
            kept.pop(next(iter(kept)))
        kept[want] = Dm
    Dm = kept[want]
    # everything Lightroom does with the curves is a function of one channel's density: one table per channel instead of a spline per pixel
    grid = np.linspace(-1.0, 3.2, 16385)
    light = np.asarray(cache["perf"], np.float64) * np.asarray(cache["base"], np.float64)
    undo = bool(cache["undo"]) if "undo" in cache else False
    table = lr_simulate(light_to_render(np.power(10.0, -grid)[:, None] * light, undo), res["curves"], axis, kind).astype(np.float32)
    idx = np.clip((Dm + 1.0) * np.float32(16384 / 4.2) + 0.5, 0, 16384).astype(np.int32)
    out = np.stack([np.take(table[:, c], idx[..., c]) for c in range(3)], axis=-1)
    M = np.asarray(cache["to_srgb"], np.float32).T
    o = np.take(_SRGB_TABLE, (np.clip(out @ M, 0, 1) * 65535 + 0.5).astype(np.int32))
    if abs(sat - 1.0) > 1e-3:
        g = o.mean(axis=2, keepdims=True)
        o = g + (o - g) * np.float32(sat)
    o = np.clip(o, 0, 1)
    img = (o[..., ::-1] * 255 + 0.5).astype(np.uint8)
    return _canvas_page(img, canvas, rot, upright)


# ---- own camera profile (DCP, the open format of Adobe's DNG specification)
# The usual camera profiles press the darkest part of the picture to 0 (black subtraction + the toe of their tone curve). On a negative the darkest
# part are the HIGHLIGHTS of the scene, and their blue - seen through the orange mask - goes first: a strongly exposed film loses it in more than half
# of the frame, and no curve brings it back. This profile does nothing of that: straight line, no black subtraction, and a gentler mix of the colour
# channels. The profiles are made on the user's computer; the only thing taken from Adobe's installed profile of a camera are the matrices that say
# how its colours relate to XYZ (needed so that Temperature / Tint keep their usual scale).
# They are made for every camera Lightroom knows in one go (about 1400 files of 0.7 KB): the name a photo gives for its camera is often not the name
# in the profile ("E-M1MarkII" / "Olympus E-M1 Mark II", "X1D II 50C" / "Hasselblad 50-15-Coated5", "EOS 200D II" / "EOS 250D"), and Lightroom
# itself offers each photo exactly the profile of its camera. Another camera later needs no second installation either.
PROFILE_NAME = "NegConvert Linear"
PROFILE_MIX = 0.6                               # 1 = the camera's full colour matrix, 0 = the bare channels
_XYZ_FROM_PROPHOTO = np.array([[0.7976749, 0.1351917, 0.0313534], [0.2880402, 0.7118741, 0.0000857], [0.0, 0.0, 0.8252100]])     # D50
_XYZ50_FROM_SRGB = np.array([[0.4360747, 0.3850649, 0.1430804], [0.2225045, 0.7168786, 0.0606169], [0.0139322, 0.0971045, 0.7141733]])


def adobe_profile_dirs():
    """folders with Adobe's standard profiles: the shared one, and the copy inside the program"""
    if sys.platform == "win32":
        shared = os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "Adobe", "CameraRaw", "CameraProfiles")
        inside = sorted(glob.glob(os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Adobe", "Adobe Lightroom Classic*", "Resources", "CameraProfiles")), reverse=True)
    else:
        shared = "/Library/Application Support/Adobe/CameraRaw/CameraProfiles"
        inside = sorted(glob.glob("/Applications/Adobe Lightroom Classic*/*.app/Contents/Resources/CameraProfiles"), reverse=True)
    return [p for p in (os.path.join(d, "Adobe Standard") for d in [shared] + inside) if os.path.isdir(p)]


PROFILE_TAGS = (50708, 50721, 50722, 50778, 50779, 50932, 50936)


def read_dcp(path, only=None):
    """tags of a DCP profile or of a DNG photo (its first directory) as {number: value}; only: just these"""
    size = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8, 11: 4, 12: 8}
    out = {}
    with open(path, "rb") as fh:
        b = fh.read(8)
        e = {b"II": "<", b"MM": ">"}[b[:2]]
        fh.seek(struct.unpack(e + "I", b[4:8])[0])
        count = struct.unpack(e + "H", fh.read(2))[0]
        head = fh.read(12 * count)
        for i in range(count):
            tag, typ, cnt = struct.unpack(e + "HHI", head[12 * i:12 * i + 8])
            if only is not None and tag not in only:
                continue
            n = size.get(typ, 1) * cnt
            raw = head[12 * i + 8:12 * i + 12][:n]
            if n > 4:
                fh.seek(struct.unpack(e + "I", raw)[0])
                raw = fh.read(n)
            if typ == 2:
                out[tag] = raw.split(b"\0")[0].decode("utf-8", "replace")
            elif typ in (5, 10):
                v = np.array(struct.unpack(e + ("I" if typ == 5 else "i") * (2 * cnt), raw), np.float64).reshape(-1, 2)
                out[tag] = v[:, 0] / v[:, 1]
            elif typ in (3, 4, 9, 11, 12):
                out[tag] = np.array(struct.unpack(e + {3: "H", 4: "I", 9: "i", 11: "f", 12: "d"}[typ] * cnt, raw))
            else:
                out[tag] = raw
    return out


def profile_matrix(xyz_to_camera, mix=PROFILE_MIX):
    """camera channels (white balanced) -> linear ProPhoto, rows add up to 1 (grey stays grey)"""
    cam = np.asarray(xyz_to_camera, np.float64).reshape(3, 3) @ _XYZ_FROM_SRGB
    cam = cam / cam.sum(axis=1, keepdims=True)
    full = np.linalg.inv(_XYZ_FROM_PROPHOTO) @ _XYZ50_FROM_SRGB @ np.linalg.inv(cam)
    full = full / full.sum(axis=1, keepdims=True)
    return (1.0 - mix) * np.eye(3) + mix * full


def make_profile(t, out_path):
    """write our straight-line profile for the camera whose colour matrices are in t (read_dcp of Adobe's profile, or of a DNG photo).
    Returns the camera name in it."""
    camera = t.get(50708, "")
    mats = [(int(t[ill][0]) if ill in t else 0, np.asarray(t[tag], np.float64)) for tag, ill in ((50721, 50778), (50722, 50779)) if tag in t and len(t[tag]) == 9]
    if not camera or not mats:
        raise RuntimeError("no colour matrices of an RGB camera")
    day = next((m for i, m in mats if i == 21), mats[-1][1])         # 21 = D65
    fwd = _XYZ_FROM_PROPHOTO @ profile_matrix(day)
    ent = []

    def text(tag, s): s = s.encode("ascii", "replace") + b"\0"; ent.append((tag, 2, len(s), s))
    def ratio(tag, m): v = np.round(np.asarray(m).reshape(-1) * 100000).astype(int); ent.append((tag, 10, len(v), b"".join(struct.pack("<ii", int(x), 100000) for x in v)))
    def short(tag, v): ent.append((tag, 3, 1, struct.pack("<H", v)))
    def whole(tag, v): ent.append((tag, 4, 1, struct.pack("<I", v)))
    text(50708, camera)                                              # UniqueCameraModel
    for k, (ill, m) in enumerate(mats):
        ratio(50721 + k, m)                                          # ColorMatrix1 / 2
        short(50778 + k, ill or 21)                                  # CalibrationIlluminant1 / 2
        ratio(50964 + k, fwd)                                        # ForwardMatrix1 / 2
    if t.get(50932):
        text(50932, t[50932])                                        # ProfileCalibrationSignature: as in the source
    text(50936, PROFILE_NAME)
    line = np.repeat(np.linspace(0.0, 1.0, 5), 2)                    # ProfileToneCurve: a straight line (without one Lightroom uses its own S-curve)
    ent.append((50940, 11, len(line), struct.pack(f"<{len(line)}f", *line)))
    whole(50941, 0)                                                  # ProfileEmbedPolicy: may be copied
    text(50942, "Made by the NegConvert plug-in on this computer")
    whole(51110, 1)                                                  # DefaultBlackRender: none
    ent.sort(key=lambda x: x[0])
    base = 8 + 2 + 12 * len(ent) + 4
    head, body = b"", b""
    for tag, typ, cnt, data in ent:
        if len(data) <= 4:
            head += struct.pack("<HHI", tag, typ, cnt) + data.ljust(4, b"\0")
        else:
            head += struct.pack("<HHII", tag, typ, cnt, base + len(body))
            body += data + b"\0" * (-len(data) % 4)
    with open(out_path, "wb") as fh:
        fh.write(b"IIRC" + struct.pack("<I", 8) + struct.pack("<H", len(ent)) + head + b"\0\0\0\0" + body)
    return camera


def make_all_profiles(out_dir, installed=None, photo=None, dirs=None):
    """our profile for every camera Adobe has one for, written into out_dir; cameras that already have ours in the folder `installed` are left out.
    photo: a DNG (it carries the matrices of its camera, which may not be in Adobe's folders). -> (files written, cameras covered in all)"""
    def key(name): return re.sub(r"\s+", " ", name).strip().lower()
    have = set()
    for p in glob.glob(os.path.join(glob.escape(installed), "*.dcp")) if installed and os.path.isdir(installed) else []:
        try:
            t = read_dcp(p, PROFILE_TAGS)
        except (OSError, KeyError, struct.error, ValueError):
            continue
        if t.get(50936) == PROFILE_NAME:
            have.add(key(t.get(50708, "")))
    sources = []
    for d in adobe_profile_dirs() if dirs is None else dirs:
        # ("... Adobe Standard.dcp" before other files of the same camera)
        sources += sorted(glob.glob(os.path.join(glob.escape(d), "*.dcp")), key=lambda p: (not p.endswith("Adobe Standard.dcp"), p))
    os.makedirs(out_dir, exist_ok=True)
    written, names = 0, set()
    for p in sources + ([photo] if photo else []):
        try:
            t = read_dcp(p, PROFILE_TAGS)
            camera = t.get(50708, "")
            if key(camera) in have:
                continue
            name = re.sub(r'[^0-9A-Za-z()+,. _-]', "_", camera)
            while name.lower() in names:
                name += "_"
            make_profile(t, os.path.join(out_dir, f"{name} {PROFILE_NAME}.dcp"))
        except (OSError, KeyError, struct.error, ValueError, RuntimeError, np.linalg.LinAlgError):
            continue                                              # not an RGB camera, or a file of another kind
        names.add(name.lower())
        have.add(key(camera))
        written += 1
    return written, len(have)


def straight_check(p0, p1):
    """two renders of one photo, the second one stop brighter: does the render follow the light in a straight line (our profile at work) or through
    a tone curve? -> (straight?, largest deviation from "twice as bright" in stops, number of steps measured)"""
    lins = []
    for p in (p0, p1):
        bgr = read_image(p)
        mx = {np.dtype(np.uint8): 255.0, np.dtype(np.uint16): 65535.0}.get(bgr.dtype, 1.0)
        lins.append(detect_colourspace(p, bgr.dtype).decode(np.maximum(bgr[..., ::-1].astype(np.float32) / mx, 0.0)).astype(np.float64))
    if lins[0].shape != lins[1].shape:
        raise RuntimeError("the two renders differ in size")
    a, b = (cv2.blur(x, (5, 5))[::3, ::3].reshape(-1) for x in lins)
    edges = np.geomspace(0.0015, 0.22, 11)
    dev = []
    for e0, e1 in zip(edges[:-1], edges[1:]):
        m = (a >= e0) & (a < e1)
        if m.sum() >= 150:
            dev.append(float(np.log2(max(np.median(b[m] / a[m]), 1e-3)) - 1.0))
    if len(dev) < 3:
        raise RuntimeError("the renders are too dark or too uniform to check the profile")
    worst = float(np.max(np.abs(dev)))
    return worst < 0.25, worst, len(dev)          # (a usual profile: 0.5 and more in the dark steps)


# ================================================================ dust and scratches
# A film scanner with an infrared lamp sees dust directly: the dyes let infrared through, dust does not. A camera has no such channel, so here dust has
# to be recognised by how it looks in the finished positive. It lies on the film itself: brighter than everything around it, as sharp as the grain, and it
# does not care what the picture shows underneath. Every candidate is measured, and the measures are weighed against each other.
DUST_LEVELS = {"weak": (1.6, 0.6, 1.5), "normal": (0.35, 0.4, 0.1), "strong": (-0.3, 0.28, -0.8)}       # strength: least score and least visibility (contrast x size) of a speck, least score of a thread
DUST_REF = 4400.0                               # all lengths below are pixels of a frame this wide


def _ellipse(n):
    n = max(1, int(round(n))) | 1
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (n, n))


# ---- specks: grains, flakes and short bits of fibre. Like the threads they are brighter than their surroundings - here in every direction.
SPECK_WEIGHTS = (                               # measure, added before its logarithm (0: taken as it is), two bends, slope before / added after each bend
    ("con", 0.02, -1.978, -1.206, -0.2917, -1.843, -3.068),
    ("clear", 0.0, 0.4075, 0.6555, -0.6468, 4.97, 3.39),
    ("top", 0.0, 0.4941, 0.6399, -3.296, 0.7139, 5.367),
    ("snr", 0.02, 3.157, 3.981, 2.284, -0.6408, 0.04491),
    ("size", 0.02, 1.601, 2.103, -0.7348, 1.464, -2.17),
    ("long", 0.02, 1.886, 2.574, 0.1927, -0.1459, -2.536),
    ("slim", 0.0, 0.369, 0.7101, -2.878, 1.868, 5.237),
    ("fill", 0.0, 1.086, 1.148, 2.523, 1.657, -0.5531),
    ("busy", 0.02, -0.9327, -0.2711, 0.1714, -1.757, -1.318),
    ("step", 0.02, -2.535, -1.537, -0.1965, 0.1011, 0.1345),
    ("sharp", 0.0, 0.2981, 0.351, 14.14, 13.21, -16.3),
    ("near", 0.5, -0.1438, 0.4055, -0.4364, -0.4448, -0.3468),
    ("lit", 0.02, -3.842, -3.156, -0.7262, -0.4541, 1.226),
    ("dip", 0.0, 0.008949, 0.09569, 1.106, -1.027, -3.135),
    ("colour", 0.02, -1.716, -0.957, -0.2689, -0.2418, -0.4717),
    ("topsat", 0.0, 0.02993, 0.07483, -2.56, -3.532, 4.018),
    ("bg", 0.0, 0.1447, 0.4262, 6.099, 2.751, -8.88),
    ("peak", 0.0, 0.3769, 0.7215, 1.689, -3.732, 8.969),
)
SPECK_BASE = -16.965


def _speck_seeds(e, sc):
    """-> working scale k, rows of (y, x, height above the brightest direction, reach) on the working grid"""
    h, w = e.shape
    k = max(1, int(round(2 * sc)))
    s = cv2.resize(e, (w // k, h // k), interpolation=cv2.INTER_AREA) if k > 1 else e
    hs, ws = s.shape
    best, reach = np.full(s.shape, -1.0, np.float32), np.zeros(s.shape, np.float32)
    for d, sig in ((4.0, 0.7), (7.0, 1.1), (12.0, 1.8)):
        m = cv2.GaussianBlur(s, (0, 0), sig)
        ring = np.full(s.shape, -1.0, np.float32)
        for a in range(12):
            t = np.pi * a / 6
            ring = np.maximum(ring, cv2.warpAffine(m, np.float32([[1, 0, d * np.cos(t)], [0, 1, d * np.sin(t)]]), (ws, hs), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT))
        q = m - ring
        better = q > best * 1.1
        best[better], reach[better] = q[better], d
    top = (best >= cv2.dilate(best, _ellipse(7))) & (best > 0.012)
    top[[0, 1, -2, -1]] = False
    top[:, [0, 1, -2, -1]] = False
    y, x = np.nonzero(top)
    return k, np.stack([y, x, best[y, x], reach[y, x]], 1).astype(np.float32), best


def speck_places(rgb, e, sc):
    """every small bright thing, measured"""
    h, w = e.shape
    k, seeds, height = _speck_seeds(e, sc)
    g = cv2.GaussianBlur(e, (0, 0), max(0.5, 0.8 * sc))
    R = int(round(34 * sc)) + 2
    G = cv2.copyMakeBorder(g, R, R, R, R, cv2.BORDER_REFLECT)
    # grain: what single points differ from their neighbours, over a coarse grid
    q = max(1, int(round(4 * sc)))
    fine = cv2.resize(np.abs(g - cv2.GaussianBlur(g, (0, 0), max(1.5, 4 * sc)))[q // 2::q, q // 2::q], (max(1, w // (12 * q)), max(1, h // (12 * q))), interpolation=cv2.INTER_AREA)
    grain = cv2.medianBlur(fine, 5) * 1.85 + 1e-4
    levels = np.array((0.012, 0.018, 0.027, 0.04, 0.06, 0.09, 0.14, 0.2, 0.3))
    crowd = []
    for v in levels:
        dots = np.zeros((h // k // 4 + 1, w // k // 4 + 1), np.float32)
        m = seeds[seeds[:, 2] > v]
        np.add.at(dots, ((m[:, 0] // 4).astype(int), (m[:, 1] // 4).astype(int)), 1.0)
        crowd.append((cv2.boxFilter(dots, -1, (9, 9), normalize=False, borderType=cv2.BORDER_CONSTANT), cv2.boxFilter(dots, -1, (27, 27), normalize=False, borderType=cv2.BORDER_CONSTANT)))
    near_ring, far_ring, rim = _ellipse(8 * sc), _ellipse(26 * sc), _ellipse(4 * sc)
    out = []
    for y, x, top, reach in seeds.tolist():
        cy, cx = int(y * k + k / 2), int(x * k + k / 2)
        sig = float(grain[min(int(cy / h * grain.shape[0]), grain.shape[0] - 1), min(int(cx / w * grain.shape[1]), grain.shape[1] - 1)])
        if top < 1.6 * sig:
            continue
        lev = int(np.argmin(np.abs(np.log(levels) - np.log(max(0.5 * top, 1e-3)))))
        near, wider = (float(c[int(y) // 4, int(x) // 4]) - 1 for c in crowd[lev])
        if near > 9:
            continue                                                        # in the middle of leaves, gravel, writing ...
        r = int(min(R, round((2.2 * reach * k + 10 * sc))))
        win = G[R + cy - r:R + cy + r + 1, R + cx - r:R + cx + r + 1]
        core = win[r - 2:r + 3, r - 2:r + 3]
        peak = float(core.max())
        level = peak - 0.55 * max(top, 0.9 * (peak - float(np.percentile(win, 75))))
        c = (win > level).astype(np.uint8)
        _, lab = cv2.connectedComponents(c, connectivity=4)
        j = np.unravel_index(int(np.argmax(core)), core.shape)
        c = (lab == lab[r - 2 + j[0], r - 2 + j[1]]).astype(np.uint8)
        ys, xs = np.nonzero(c)
        area = len(ys)
        if area < 3 or ys.min() == 0 or xs.min() == 0 or ys.max() == 2 * r or xs.max() == 2 * r:
            continue                                                        # runs out of the window: part of something larger
        c2 = cv2.dilate(c, near_ring)
        ring = (cv2.dilate(c, far_ring) > 0) & (c2 == 0)
        v = win[ring]
        if v.size < 20:
            continue
        p5, mid, p90, p98 = (float(t) for t in np.percentile(v, (5, 50, 90, 98)))
        inside = win[c > 0]
        around = G[R + cy - R:R + cy + R + 1, R + cx - R:R + cx + R + 1]
        high = float(np.percentile(inside, 80))
        con = high - mid
        if con < 0.02:
            continue
        my, mx = float(ys.mean()), float(xs.mean())
        if area > 5:
            a_, b_, d_ = float(((xs - mx) ** 2).mean()), float(((xs - mx) * (ys - my)).mean()), float(((ys - my) ** 2).mean())
            root = (((a_ - d_) / 2) ** 2 + b_ * b_) ** 0.5
            l1, l2 = (a_ + d_) / 2 + root, max((a_ + d_) / 2 - root, 0.05)
            t = 0.5 * np.arctan2(2 * b_, a_ - d_)
        else:
            l1 = l2 = area / 12.0
            t = 0.0
        ry, rx = np.nonzero(ring)
        side = (rx - mx) * -np.sin(t) + (ry - my) * np.cos(t)
        one, two = v[side > 0], v[side <= 0]
        step = abs(float(np.median(one)) - float(np.median(two))) / con if one.size > 8 and two.size > 8 else 0.0
        turn = (rx - mx) * np.cos(t) + (ry - my) * np.sin(t)
        one, two = v[turn > 0], v[turn <= 0]
        step = max(step, abs(float(np.median(one)) - float(np.median(two))) / con if one.size > 8 and two.size > 8 else 0.0)
        dy, dx = np.gradient(win)
        sharp = float(np.percentile(np.hypot(dy, dx)[c2 > 0], 92)) / con * sc ** 0.5
        y0, x0 = cy - r, cx - r
        a0, a1, b0, b1 = max(0, y0), min(h, y0 + 2 * r + 1), max(0, x0), min(w, x0 + 2 * r + 1)
        part = rgb[a0:a1, b0:b1].astype(np.float32) / 65535.0
        in_, ring_ = c[a0 - y0:a1 - y0, b0 - x0:b1 - x0] > 0, ring[a0 - y0:a1 - y0, b0 - x0:b1 - x0]
        if not in_.any() or not ring_.any():
            continue
        colour = part[in_].mean(0)
        under = part[ring_].mean(0)
        gain = colour - under
        lit = float((around[::2, ::2] > high - 0.25 * con).mean()) - 1.6 * area / around.size      # as bright as itself nearby: then it is a gap between dark things
        under_rim = win[(c2 > 0) & (cv2.dilate(c, rim) == 0)]
        dip = (mid - float(np.percentile(under_rim, 20))) / con if under_rim.size > 5 else 0.0
        whole = ((win > mid + 0.3 * con) & (c2 > 0)) | (c > 0)                 # its faint rim as well
        ys, xs = np.nonzero(whole)
        out.append(dict(at=(cy, cx), box=(x0 + int(xs.min()), y0 + int(ys.min()), int(xs.max() - xs.min()) + 1, int(ys.max() - ys.min()) + 1), cut=whole[ys.min():ys.max() + 1, xs.min():xs.max() + 1].astype(np.uint8),
                        con=con, clear=(high - p98) / con, top=top / con, snr=con * area ** 0.5 / sig, size=(area / sc / sc) ** 0.5, long=3.46 * l1 ** 0.5 / sc, slim=(l2 / l1) ** 0.5, fill=area / max(1.0, 10.9 * (l1 * l2) ** 0.5),
                        busy=(p90 - p5) / con, step=step, sharp=sharp, near=near, lit=max(0.0, lit), dip=dip, colour=float(np.ptp(gain)) / max(float(gain.mean()), 1e-3), topsat=float(np.ptp(colour)), bg=mid, peak=high))
    if out:
        # drops, lamps and glare are soft and come in groups; dust lies on the film itself and is as sharp as the grain
        at = np.array([f["at"] for f in out], np.float32)
        t = np.array([(f["con"], f["sharp"], f["clear"]) for f in out], np.float32)
        for f in out:
            f["glare"] = 0
            if f["sharp"] < 0.26:
                like = (np.hypot(at[:, 0] - f["at"][0], at[:, 1] - f["at"][1]) < 300 * sc) & (t[:, 0] > 0.5 * f["con"]) & (t[:, 1] < 0.26) & (t[:, 2] > 0.25)
                f["glare"] = int(like.sum()) - 1
    return out


def speck_score(f):
    total = SPECK_BASE
    for name, add, k1, k2, w0, w1, w2 in SPECK_WEIGHTS:
        v = float(np.log(max(f[name], 0.0) + add)) if add else f[name]
        total += w0 * v + w1 * max(0.0, v - k1) + w2 * max(0.0, v - k2)
    return total


# ---- threads: hairs and fibres, the commonest dust on film: 2-6 pixels wide, long, curled like an S. They cross light and dark parts of the picture, so
# there is no even rim to measure as with specks: they are followed as lines and judged by their course.
THREAD_WEIGHTS = (                              # measure, taken as logarithm, two bends, slope before / added after each bend; found from 22 real threads, 533 simulated ones
    ("L", True, 3.954, 4.671, 0.01999, -0.7265, -1.807),
    ("con", True, -2.771, -1.883, 1.12, -1.031, -1.586),
    ("snr", True, 2.776, 3.755, 1.021, 0.1467, -1.304),
    ("solid", False, 0.9528, 1, 3.241, -4.512, 0),
    ("least", False, 0.6336, 0.8135, 0.003177, 6.523, 1.763),
    ("width", False, 4.09, 5.869, -0.3498, -0.6193, -0.5535),
    ("turn", True, -0.2032, 0.6996, 0.942, 0.503, 1.3),
    ("arc", True, -0.7973, 0.8676, 0.08687, -0.00871, 0.3694),
    ("comp", True, -3.545, -2.825, -1.783, -0.3004, -0.6441),
    ("rough", True, -0.8012, 0.3006, -0.369, 0.18, 0.08741),
    ("ends", True, 0.5495, 1.358, -0.1504, 0.1302, -0.1072),
    ("kink", False, 0.2747, 0.5315, 0.2348, -1.764, -1.858),
    ("jitter", True, -1.363, -1.085, -1.532, -3.237, 0.7755),
    ("topsat", False, 0.02487, 0.07234, -7.492, -2.702, 8.107),
    ("straight", False, 0.8356, 0.9409, -1.808, -13.45, -36.89),
    ("bg", False, 0.1555, 0.513, 1.508, 0.6617, 7.045),
    ("kin", True, 0.9538, 2.636, -0.5552, -0.1209, -0.02992),
)                                               # and 33000 lines of 13 finished pictures
THREAD_BASE = -7.2924


def _thread_crests(e, sc):
    """e: encoded grey 0..1. -> working scale k, response b (how much brighter than BOTH sides: an edge is brighter than one), crest lines 1 px wide"""
    h, w = e.shape
    k = max(1, int(round(2 * sc)))
    s = cv2.resize(e, (w // k, h // k), interpolation=cv2.INTER_AREA) if k > 1 else e
    hs, ws = s.shape
    n, r = 12, 9
    b = np.full(s.shape, -1.0, np.float32)
    ang = np.zeros(s.shape, np.uint8)
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1].astype(np.float32)

    def moved(m, dx, dy):
        return cv2.warpAffine(m, np.float32([[1, 0, -dx], [0, 1, -dy]]), (ws, hs), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    for a in range(n):
        t = np.pi * a / n
        u, v = xx * np.cos(t) + yy * np.sin(t), -xx * np.sin(t) + yy * np.cos(t)
        f = np.exp(-v * v / 2 / 0.75 ** 2 - u * u / 2 / 3.0 ** 2)
        m = cv2.filter2D(s, cv2.CV_32F, f / f.sum(), borderType=cv2.BORDER_REFLECT)
        nx, ny = -np.sin(t), np.cos(t)
        for d, more in ((3.0, 1.0), (5.0, 1.15)):
            q = m - np.maximum(moved(m, d * nx, d * ny), moved(m, -d * nx, -d * ny))
            better = q > b * more
            b[better] = q[better]
            ang[better] = a
    crest = np.zeros(s.shape, bool)
    for a in range(n):
        t = np.pi * a / n
        nx, ny = -np.sin(t), np.cos(t)
        crest |= (ang == a) & (b >= moved(b, nx, ny)) & (b > moved(b, -nx, -ny))
    return k, b, crest


def _thread_pieces(crest, least=4):
    """crest lines -> ordered pixel paths (y, x), cut where lines meet"""
    c = crest.copy()
    c[[0, -1]] = False
    c[:, [0, -1]] = False
    u = c.astype(np.uint8)
    ring = [np.roll(u, (-dy, -dx), (0, 1)) for dy, dx in ((-1, -1), (-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1), (0, -1))]
    ways = sum(((ring[i] == 0) & (ring[(i + 1) % 8] == 1)).astype(np.uint8) for i in range(8))
    knot = cv2.dilate((c & (ways >= 3)).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    m = (c & ~knot).astype(np.uint8)
    _, lab, st, _ = cv2.connectedComponentsWithStats(m, connectivity=8)
    ys, xs = np.nonzero(m)
    order = np.argsort(lab[ys, xs], kind="stable")
    ys, xs, sizes = ys[order], xs[order], st[1:, cv2.CC_STAT_AREA]
    at = np.concatenate([[0], np.cumsum(sizes)])
    steps = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1))
    out = []
    for i in np.flatnonzero(sizes >= least):
        pts = set(zip(ys[at[i]:at[i + 1]].tolist(), xs[at[i]:at[i + 1]].tolist()))

        def farthest(p0):
            prev, todo = {p0: None}, [p0]
            for p in todo:
                for dy, dx in steps:
                    q = (p[0] + dy, p[1] + dx)
                    if q in pts and q not in prev:
                        prev[q] = p
                        todo.append(q)
            return todo[-1], prev
        end, prev = farthest(farthest(next(iter(pts)))[0])
        way = [end]
        while prev[way[-1]] is not None:
            way.append(prev[way[-1]])
        if len(way) >= least:
            out.append(np.array(way, np.float32))
    return out


def _thread_link(seg, b, gap=9.0):
    """joins pieces that continue each other (a thread crosses other lines, and the crest breaks in sharp bends)"""
    n = len(seg)
    high = [float(np.median(b[s[:, 0].astype(int), s[:, 1].astype(int)])) for s in seg]
    ends = []
    for s in seg:
        j = min(len(s) - 1, 7)
        for p, q in ((s[0], s[j]), (s[-1], s[-1 - j])):
            d = p - q
            d = d / max(float(np.hypot(d[0], d[1])), 1e-6)
            ends.append((float(p[0]), float(p[1]), float(d[0]), float(d[1])))
    cells = {}
    for i, p in enumerate(ends):
        cells.setdefault((int(p[0] // gap), int(p[1] // gap)), []).append(i)
    pairs = []
    for i, p in enumerate(ends):
        cy, cx = int(p[0] // gap), int(p[1] // gap)
        for c in ((y, x) for y in (cy - 1, cy, cy + 1) for x in (cx - 1, cx, cx + 1)):
            for j in cells.get(c, ()):
                if j <= i or j // 2 == i // 2:
                    continue
                q = ends[j]
                dy, dx = q[0] - p[0], q[1] - p[1]
                dist = (dy * dy + dx * dx) ** 0.5
                if dist > gap:
                    continue
                close = dist < 4
                a1, a2 = ((dy * p[2] + dx * p[3]) / dist, -(dy * q[2] + dx * q[3]) / dist) if dist > 2 else (1.0, 1.0)
                a3 = -(p[2] * q[2] + p[3] * q[3])
                if min(a1, a2) < (0.0 if close else 0.7) or a3 < (-0.2 if close else 0.45):
                    continue
                hi, hj = high[i // 2], high[j // 2]
                ratio = max(hi, hj) / max(min(hi, hj), 1e-4)
                if ratio <= 2.6:
                    pairs.append((dist / gap + 3 - a1 - a2 - a3 + 0.8 * (ratio - 1), i, j))
    pairs.sort()
    mate, root = {}, list(range(n))

    def find(i):
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i
    for _, i, j in pairs:
        if i not in mate and j not in mate and find(i // 2) != find(j // 2):
            mate[i], mate[j] = j, i
            root[find(i // 2)] = find(j // 2)
    used, out = [False] * n, []
    for i in range(2 * n):
        if i in mate or used[i // 2]:
            continue
        way = []
        while True:
            s = seg[i // 2]
            used[i // 2] = True
            way.append(s if i % 2 == 0 else s[::-1])
            if i ^ 1 not in mate:
                break
            i = mate[i ^ 1]
        out.append(np.concatenate(way))
    return out


def _thread_smooth(p, sig):
    r = int(3 * sig) + 1
    g = np.exp(-np.arange(-r, r + 1) ** 2 / 2 / sig ** 2)
    g /= g.sum()
    a = np.concatenate([2 * p[0] - p[1:r + 1][::-1], p, 2 * p[-1] - p[-r - 1:-1][::-1]]) if len(p) > r else np.concatenate([np.repeat(p[:1], r, 0), p, np.repeat(p[-1:], r, 0)])
    return np.stack([np.convolve(a[:, 0], g, "valid"), np.convolve(a[:, 1], g, "valid")], 1)


def _thread_cuts(p, g, k, sc):
    """p: a followed line (y, x on the working grid) -> its points one by one, their places in the picture, and the cuts across it, centred on the crest"""
    d = np.concatenate([[0], np.cumsum(np.hypot(np.diff(p[:, 0]), np.diff(p[:, 1])))])
    length = float(d[-1])
    t = np.linspace(0, length, max(2, int(round(length)) + 1))
    q = np.stack([np.interp(t, d, p[:, 0]), np.interp(t, d, p[:, 1])], 1)
    tan = np.gradient(_thread_smooth(q, 2.0), axis=0)
    tan /= np.maximum(np.hypot(tan[:, 0], tan[:, 1]), 1e-6)[:, None]
    nor = np.stack([-tan[:, 1], tan[:, 0]], 1)
    full = q * k + (k - 1) / 2
    R = 14
    off = np.arange(-R, R + 1) * sc
    my, mx = (full[:, :1] + nor[:, :1] * off).astype(np.float32), (full[:, 1:] + nor[:, 1:] * off).astype(np.float32)
    cut = cv2.remap(g, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    # centre every cut on the crest
    c = (np.argmax(cv2.blur(cut, (1, 5))[:, R - 3:R + 4], 1) - 3).astype(np.float64)
    if len(c) > 4:
        c = np.convolve(np.concatenate([[c[0]] * 2, c, [c[-1]] * 2]), np.ones(5) / 5, "valid")
    c = np.round(c).astype(int)
    pick = np.clip(np.arange(-11, 12) + R + c[:, None], 0, 2 * R)
    return q, full + nor * (c * sc)[:, None], np.take_along_axis(cut, pick, 1)


def _thread_contrast(cut):
    calm = cv2.blur(cut, (1, 7))
    left, right = calm[:, 2:6].mean(1), calm[:, 17:21].mean(1)
    return calm[:, 10:13].mean(1) - np.maximum(left, right), left, right


def _thread_measure(q, centre, cut, rgb, g, k, sc, b, crest):
    """the cuts lie side by side, so that the whole length of the line speaks at once"""
    length = float(np.hypot(np.diff(q[:, 0]), np.diff(q[:, 1])).sum())
    con, left, right = _thread_contrast(cut)
    C = max(float(np.median(con)), 1e-4)
    mean = np.median(cut, 0)
    half = 0.5 * (max(float(mean[2:6].mean()), float(mean[17:21].mean())) + float(mean[10:13].max()))
    lo = hi = 11
    while lo > 0 and mean[lo - 1] > half:
        lo -= 1
    while hi < 22 and mean[hi + 1] > half:
        hi += 1
    part = lambda i, j: min(max((half - float(mean[j])) / max(float(mean[i] - mean[j]), 1e-6), 0.0), 1.0)
    width = hi - lo + (1 - part(lo, lo - 1) if lo > 0 else 1) + (1 - part(hi, hi + 1) if hi < 22 else 1)
    wide = _thread_smooth(q, 3.0)
    turn = np.unwrap(np.arctan2(np.gradient(wide[:, 0]), np.gradient(wide[:, 1])))
    six = min(6, max(1, len(turn) // 4))
    # distance from the best circle through it: the picture's own curves are round, a thread is not
    A = np.c_[2 * wide, np.ones(len(wide))]
    o = np.linalg.lstsq(A, (wide ** 2).sum(1), rcond=None)[0]
    rad = np.sqrt(max(o[2] + o[0] ** 2 + o[1] ** 2, 1e-6))
    if rad < 1e5:
        arc = float(np.sqrt(np.mean((np.hypot(wide[:, 0] - o[0], wide[:, 1] - o[1]) - rad) ** 2)))
    else:
        m = wide - wide.mean(0)
        arc = float(np.sqrt(max(np.linalg.eigvalsh(m.T @ m / len(m))[0], 0)))
    # other lines close by
    y0, x0 = (max(0, int(v) - 30) for v in q.min(0))
    y1, x1 = (int(v) + 31 for v in q.max(0))
    near = b[y0:y1, x0:x1]
    own = np.zeros(near.shape, np.uint8)
    cv2.polylines(own, [np.round((q - (y0, x0))[:, ::-1]).astype(np.int32).reshape(-1, 1, 2)], False, 1, 1)
    zone = (cv2.dilate(own, np.ones((51, 51), np.uint8)) > 0) & (cv2.dilate(own, np.ones((7, 7), np.uint8)) == 0)
    comp = float((crest[y0:y1, x0:x1] & zone & (near > 0.5 * C)).sum()) / max(1, int(zone.sum()))
    spread = lambda v: float(np.percentile(v, 90) - np.percentile(v, 10))
    flank = cut[:, :7]
    grain = float(np.median(np.abs(flank - cv2.blur(flank, (5, 5))))) * 1.48 + 1e-4
    beyond = []
    for a, z in ((q[0], q[min(len(q) - 1, 6)]), (q[-1], q[max(0, len(q) - 7)])):
        u = (a - z) / max(float(np.hypot(*(a - z))), 1e-6)
        pts = np.array([a + u * i + np.array([-u[1], u[0]]) * j for i in (4, 7, 10) for j in (-6, -3, 0, 3, 6)]) * k
        iy, ix = np.clip(pts[:, 0], 0, g.shape[0] - 1).astype(int), np.clip(pts[:, 1], 0, g.shape[1] - 1).astype(int)
        beyond.append(float(np.ptp(g[iy, ix])) / C)
    win = max(5, min(15, len(con) // 3))
    iy, ix = np.clip(centre[:, 0], 0, g.shape[0] - 1).astype(int), np.clip(centre[:, 1], 0, g.shape[1] - 1).astype(int)
    top = np.median(rgb[iy, ix].astype(np.float32), 0) / 65535.0
    return dict(path=q, centre=centre, along=con, L=length * k / sc, con=C, solid=float((con > 0.35 * C).mean()), least=float(np.convolve(con, np.ones(win) / win, "valid").min()) / C,
                width=float(width), side=float(np.median(np.abs(left - right))) / C, turn=float(np.abs(np.diff(turn)).sum()), kink=float(np.abs(turn[six:] - turn[:-six]).max()) if len(turn) > six else 0.0,
                jitter=float(np.sqrt(np.mean(((q - wide) ** 2).sum(1)))), straight=float(np.hypot(*(q[-1] - q[0]))) / max(length, 1e-6), arc=arc * k / sc, comp=comp,
                rough=(spread(left) + spread(right)) / 2 / C, bg=float(np.median(np.minimum(left, right))), snr=C * length ** 0.5 / grain, ends=max(beyond), topsat=float(np.ptp(top)))


def thread_lines(rgb, e, sc):
    """every thin bright line of the picture, followed and measured"""
    k, b, crest = _thread_crests(e, sc)
    way = _thread_link(_thread_pieces(crest & (b > 0.012)), b)
    g = cv2.GaussianBlur(e, (0, 0), max(0.5, 0.6 * sc))
    least = 26 * sc / k                                                     # shorter things are found as specks
    levels = (0.008, 0.012, 0.018, 0.027, 0.04, 0.06, 0.09, 0.14, 0.2)
    crowd = [cv2.boxFilter((crest & (b > v)).astype(np.float32), -1, (51, 51))[::4, ::4] for v in levels]
    out = []

    def add(p):
        q, centre, cut = _thread_cuts(p, g, k, sc)
        # it may lose itself in the grain or run on along something else: keep what holds its contrast
        c = np.convolve(np.pad(_thread_contrast(cut)[0], 4, mode="edge"), np.ones(9) / 9, "valid")
        ok = (c > 0.42 * float(np.percentile(c, 65))).astype(np.uint8).reshape(1, -1)
        ok = cv2.morphologyEx(ok, cv2.MORPH_CLOSE, np.ones((1, 9), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=0)[0]
        at = np.flatnonzero(np.diff(np.concatenate([[0], ok.astype(np.int8), [0]])))
        for i, j in zip(at[::2], at[1::2]):
            if j - i >= max(least, 5):
                out.append(_thread_measure(q[i:j], centre[i:j], cut[i:j], rgb, g, k, sc, b, crest))
    for p in way:
        if len(p) < least:
            continue
        iy, ix = p[:, 0].astype(int), p[:, 1].astype(int)
        v = b[iy, ix]
        if float(np.percentile(v, 70)) < 0.018:
            continue
        lev = int(np.argmin(np.abs(np.log(np.array(levels)) - np.log(max(0.5 * float(np.median(v)), 1e-3)))))
        if float(np.median(crowd[lev][np.minimum(iy // 4, crowd[lev].shape[0] - 1), np.minimum(ix // 4, crowd[lev].shape[1] - 1)])) > 0.16:
            continue                                                        # in the middle of texture: hopeless, and there are thousands of them
        add(p)
    thread_kin(out, out)
    return out


def thread_kin(lines, everything):
    """how many other lines of this photo look alike: railings, wires and stems come in numbers, threads do not"""
    if not everything:
        return
    t = np.array([(f["con"], f["width"], f["side"], f["L"]) for f in everything])
    for f in lines:
        like = (t[:, 0] > 0.7 * f["con"]) & (np.abs(t[:, 1] - f["width"]) < 1.2) & (t[:, 2] < 0.5) & (t[:, 3] > 0.5 * min(f["L"], 120))
        f["kin"] = max(0.0, float(like.sum()) - (lines is everything)) / 10


def thread_score(f):
    total = THREAD_BASE
    for name, log, k1, k2, w0, w1, w2 in THREAD_WEIGHTS:
        v = float(np.log(max(f[name], 0.0) + 0.01)) if log else f[name]
        total += w0 * v + w1 * max(0.0, v - k1) + w2 * max(0.0, v - k2)
    return total


def find_threads(rgb, e, least):
    """-> mask of the threads (0 / 1), list of the measured lines"""
    sc = max(e.shape) / DUST_REF
    lines = thread_lines(rgb, e, sc)
    for f in lines:
        f["score"] = thread_score(f)
    good = [f for f in lines if f["score"] >= least]
    # what continues a found thread behind a crossing or a faint stretch belongs to it
    rest = [f for f in lines if least > f["score"] >= least - 2.5]
    todo = [f for f in good if f["score"] >= 1.0]
    reach = 34 * sc

    def tips(f):
        c = f["centre"]
        j = min(len(c) - 1, 8)
        return ((c[0], c[0] - c[j]), (c[-1], c[-1] - c[-1 - j]))
    while todo:
        f = todo.pop()
        for p, d in tips(f):
            for o in list(rest):
                if not (0.4 < o["con"] / f["con"] < 2.5 and abs(o["width"] - f["width"]) < 2):
                    continue
                for q, u in tips(o):
                    way = q - p
                    dist = float(np.hypot(*way))
                    if dist < reach and float(d @ -u) > 0.5 * np.hypot(*d) * np.hypot(*u) and (dist < 8 * sc or float(way @ d) > 0.6 * dist * np.hypot(*d)):
                        rest = [r for r in rest if r is not o]
                        good.append(o)
                        todo.append(o)
                        break
    mask = np.zeros(e.shape, np.uint8)
    for f in good:
        c = np.round(_thread_smooth(f["centre"], 1.0)[:, ::-1] * 16).astype(np.int32).reshape(-1, 1, 2)
        cv2.polylines(mask, [c], False, 1, max(2, int(round(f["width"] * sc * 1.1))), cv2.LINE_8, 4)
    return mask, good


def find_dust(rgb, strength="normal"):
    """rgb: uint16 picture (encoded). -> label image (0 = clean, n = place number n), list of dicts (box = x, y, w, h ...), the most visible place first"""
    least_speck, least_seen, least_thread = DUST_LEVELS[strength]
    h, w = rgb.shape[:2]
    sc = max(h, w) / DUST_REF
    e = (rgb.astype(np.float32) @ np.float32([0.3, 0.5, 0.2])) / 65535.0
    specks = [f for f in speck_places(rgb, e, sc) if f["con"] * f["size"] >= least_seen and f.setdefault("score", speck_score(f)) >= least_speck]
    crisp = np.array([(*f["at"], f["con"]) for f in specks if f["sharp"] >= 0.26], np.float32).reshape(-1, 3)
    # a group of soft spots is drops or glare - unless it stands out too clearly for that, or there is at least as much crisp dust around it
    specks = [f for f in specks if f["glare"] < 3 or f["score"] > 4.2 or f["glare"] <= ((np.hypot(crisp[:, 0] - f["at"][0], crisp[:, 1] - f["at"][1]) < 300 * sc) & (crisp[:, 2] > 0.5 * f["con"])).sum()]
    mask, lines = find_threads(rgb, e, least_thread)
    for f in specks:
        x, y, bw, bh = f["box"]
        x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + bw, w), min(y + bh, h)
        if x1 > x0 and y1 > y0:
            mask[y0:y1, x0:x1] |= f["cut"][y0 - y:y1 - y, x0 - x:x1 - x]
    # one number for every place: what touches is one
    n, lab, st, _ = cv2.connectedComponentsWithStats(cv2.dilate(mask, np.ones((3, 3), np.uint8)), connectivity=8)
    lab = lab * mask
    con, line = np.zeros(n, np.float32), np.zeros(n, bool)
    for f in specks + lines:
        cy, cx = f["at"] if "at" in f else f["centre"][len(f["centre"]) // 2]
        cy, cx = int(round(cy)), int(round(cx))
        near = lab[max(cy - 3, 0):cy + 4, max(cx - 3, 0):cx + 4]
        i = int(near.max()) if near.size else 0
        con[i], line[i] = max(con[i], f["con"]), line[i] or "at" not in f
    area = np.bincount(lab[mask > 0], minlength=n)
    order = sorted((i for i in range(1, n) if area[i]), key=lambda i: -float(con[i]) * float(area[i]) ** 0.5)
    lut = np.zeros(n, np.int32)
    lut[order] = np.arange(1, len(order) + 1)
    found = [dict(box=tuple(int(v) for v in st[i, :4]), con=float(con[i]), thread=bool(line[i])) for i in order]
    print(f"  specks {len(specks)}, threads {len(lines)}")
    return lut[lab], found


def heal_dust(rgb, labels, skip=()):
    """fills every found place from its own neighbourhood: a patch of real picture (with its grain) that fits the rim, levelled to the rim.
    Changes only the found places. -> picture (copy), mask of the changed pixels"""
    h, w = rgb.shape[:2]
    sc = max(h, w) / DUST_REF
    out = rgb.astype(np.float32)
    keep = np.ones(int(labels.max()) + 1, np.uint8)
    keep[0] = 0
    for s in skip:
        if 0 < s < len(keep):
            keep[s] = 0
    mask = keep[labels]
    grown = cv2.dilate(mask, _ellipse(5 * sc + 2))                          # dust has a soft rim
    all_dust = cv2.dilate((labels > 0).astype(np.uint8), _ellipse(5 * sc + 2))
    src = out.copy()
    low = cv2.GaussianBlur(src, (0, 0), max(0.8, 1.5 * sc))
    n, lab, st, _ = cv2.connectedComponentsWithStats(grown, connectivity=8)
    weight = np.zeros((h, w), np.float32)
    acc = np.zeros((h, w, 3), np.float32)
    tile = max(12, int(round(30 * sc)))
    angles = np.arange(16) * np.pi / 8
    for i in range(1, n):
        x, y, bw, bh, area = (int(v) for v in st[i])
        nx, ny = max(1, int(np.ceil(bw / tile))), max(1, int(np.ceil(bh / tile)))
        for ty in range(ny):
            for tx in range(nx):
                tx0, tx1 = x + bw * tx // nx, x + bw * (tx + 1) // nx
                ty0, ty1 = y + bh * ty // ny, y + bh * (ty + 1) // ny
                piece = lab[ty0:ty1, tx0:tx1] == i
                if not piece.any():
                    continue
                yy, xx = np.nonzero(piece)
                tx0, tx1, ty0, ty1 = tx0 + xx.min(), tx0 + xx.max() + 1, ty0 + yy.min(), ty0 + yy.max() + 1
                m = int(round(9 * sc)) + 2
                wx0, wx1, wy0, wy1 = max(0, tx0 - m), min(w, tx1 + m), max(0, ty0 - m), min(h, ty1 + m)
                win = (slice(wy0, wy1), slice(wx0, wx1))
                todo = np.zeros((wy1 - wy0, wx1 - wx0), np.uint8)
                o = 3                                                       # (pieces overlap a little, so that no seam shows)
                q = (slice(max(wy0, ty0 - o), min(wy1, ty1 + o)), slice(max(wx0, tx0 - o), min(wx1, tx1 + o)))
                todo[q[0].start - wy0:q[0].stop - wy0, q[1].start - wx0:q[1].stop - wx0] = lab[q] == i
                rim = (all_dust[win] == 0)
                if rim.sum() < 12:
                    continue
                r0 = 0.5 * float(np.hypot(*todo.shape)) if min(tx1 - tx0, ty1 - ty0) > 0.6 * tile else 0.0
                wd = 2.0 * float(cv2.distanceTransform(cv2.copyMakeBorder(todo, 1, 1, 1, 1, cv2.BORDER_CONSTANT), cv2.DIST_L2, 3).max())
                best = None
                a = low[win]
                for r in (wd + 3, wd * 1.5 + 6, wd * 2 + 14, wd * 2 + 28, wd * 2 + 48):
                    for t in angles:
                        dx, dy = int(round(r * np.cos(t))), int(round(r * np.sin(t)))
                        if wx0 + dx < 0 or wy0 + dy < 0 or wx1 + dx > w or wy1 + dy > h:
                            continue
                        sw = (slice(wy0 + dy, wy1 + dy), slice(wx0 + dx, wx1 + dx))
                        bad = all_dust[sw] > 0
                        if (bad & (todo > 0)).any():
                            continue
                        ok = rim & ~bad
                        if ok.sum() < 0.5 * rim.sum():
                            continue
                        d = (a - low[sw])[ok]
                        dm = d - d.mean(axis=0)
                        cost = float((dm * dm).mean()) + 0.15 * float((d.mean(axis=0) ** 2).mean()) + (60.0 * r / (30 * sc)) ** 2 * 0.2
                        if best is None or cost < best[0]:
                            best = (cost, sw, ok)
                t_ = (todo > 0)
                if best is None:                                            # nowhere to copy from: smooth fill from the rim
                    f = rim.astype(np.float32)
                    k = max(2.0, wd)
                    fill = cv2.GaussianBlur(src[win] * f[..., None], (0, 0), k) / np.maximum(cv2.GaussianBlur(f, (0, 0), k), 1e-6)[..., None]
                    patch = fill
                else:
                    _, sw, ok = best
                    f = ok.astype(np.float32)
                    k = max(2.0, 0.6 * wd)
                    dif = (low[win] - low[sw]) * f[..., None]               # level it to the rim
                    num = cv2.GaussianBlur(dif, (0, 0), k) + 1e-4 * cv2.GaussianBlur(dif, (0, 0), 3 * k)
                    den = cv2.GaussianBlur(f, (0, 0), k) + 1e-4 * cv2.GaussianBlur(f, (0, 0), 3 * k)
                    patch = src[sw] + num / np.maximum(den, 1e-9)[..., None]
                wt = t_.astype(np.float32)
                acc[win] += patch * wt[..., None]
                weight[win] += wt
    done = weight > 0
    new = out.copy()
    new[done] = acc[done] / weight[done][:, None]
    soft = cv2.GaussianBlur((done).astype(np.float32), (0, 0), max(0.6, 0.9 * sc))
    soft = np.where(done, np.clip(soft * 1.6 - 0.3, 0, 1), 0)[..., None]   # only the found places change; their rim fades in
    res = out * (1 - soft) + new * soft
    res = np.where(done[..., None], np.clip(res + 0.5, 0, 65535), rgb).astype(np.uint16)
    return res, done


def _tiff_layout(path):
    """where the pixels of an uncompressed 16-bit RGB TIFF lie (that is what Lightroom exports): byte order, height, width, strip offsets, rows per strip"""
    with open(path, "rb") as f:
        head = f.read(8)
        e = {b"II": "<", b"MM": ">"}.get(head[:2])
        if e is None or struct.unpack(e + "H", head[2:4])[0] != 42:
            raise ValueError("unsupported TIFF layout (not a classic TIFF)")
        f.seek(struct.unpack(e + "I", head[4:8])[0])
        n = struct.unpack(e + "H", f.read(2))[0]
        raw = [struct.unpack(e + "HHI4s", f.read(12)) for _ in range(n)]
        tags = {}
        for tag, typ, cnt, val in raw:
            code = {1: "B", 3: "H", 4: "I"}.get(typ)
            if code is None:
                continue
            size = struct.calcsize(code) * cnt
            if size > 4:
                f.seek(struct.unpack(e + "I", val)[0])
                val = f.read(size)
            tags[tag] = struct.unpack(e + code * cnt, val[:size])
    one = lambda tag, default=None: tags[tag][0] if tag in tags else default
    facts = dict(bits=tags.get(258), compression=one(259, 1), samples=one(277), planar=one(284, 1), predictor=one(317, 1), format=one(339, 1))
    if facts != dict(bits=(16, 16, 16), compression=1, samples=3, planar=1, predictor=1, format=1) or 273 not in tags:
        raise ValueError(f"unsupported TIFF layout ({facts})")
    h, w = one(257), one(256)
    return e, h, w, tags[273], min(one(278, h), h)


def _tiff_strips(path, mode):
    e, h, w, offsets, rows = _tiff_layout(path)
    for k, off in enumerate(offsets):
        y0, y1 = k * rows, min(h, (k + 1) * rows)
        if y1 > y0:
            yield y0, y1, np.memmap(path, dtype=e + "u2", mode=mode, offset=off, shape=(y1 - y0, w, 3))


def read_tiff16(path):
    _, h, w, _, _ = _tiff_layout(path)
    out = np.empty((h, w, 3), np.uint16)
    for y0, y1, part in _tiff_strips(path, "r"):
        out[y0:y1] = part
        del part
    return out


def save_healed(src, dst, healed, changed):
    """a copy of the TIFF in which only the healed pixels are different: profile, capture date, camera data ... stay as Lightroom wrote them"""
    tmp = dst + ".part"
    try:
        shutil.copyfile(src, tmp)
        for y0, y1, part in _tiff_strips(tmp, "r+"):
            c = changed[y0:y1]
            if c.any():
                part[c] = healed[y0:y1][c]
                part.flush()
            del part
        gc.collect()
        if not np.array_equal(read_tiff16(tmp), healed):
            raise IOError("the written file differs from the result")
        gc.collect()
        if os.path.exists(dst):
            raise IOError("the file exists already: " + dst)
        os.rename(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _to_screen(rgb, cs):
    """uint16 picture in its own colour space -> uint8 BGR for the screen"""
    lin = cs.decode(rgb.astype(np.float32) / 65535.0)
    if cs.to_srgb is not None:
        lin = lin @ cs.to_srgb.T.astype(np.float32)
    return (np.clip(lin_to_srgb(lin), 0, 1) * 255 + 0.5).astype(np.uint8)[..., ::-1]


DUST_PAGES = 8                                  # close-ups: at most this many pages (the most visible places come first)


def dust_pictures(rgb, healed, found, cs, prefix, canvas):
    """what the plug-in's window shows: <prefix>_0.jpg the picture with numbered boxes, _1.jpg the cleaned picture, _2.jpg ... close-ups before | after.
    -> number of pages with close-ups, how many places they show"""
    cw, ch = canvas
    h, w = rgb.shape[:2]
    k = min(cw / w, ch / h)
    ox, oy = (cw - max(1, int(round(w * k)))) // 2, (ch - max(1, int(round(h * k)))) // 2
    small = lambda a: _canvas_page(_to_screen(cv2.resize(a, (max(1, int(round(w * k))), max(1, int(round(h * k)))), interpolation=cv2.INTER_AREA), cs), canvas)
    page = small(rgb)
    yellow, black, font = (0, 235, 255), (0, 0, 0), cv2.FONT_HERSHEY_SIMPLEX
    taken = np.zeros((ch, cw), bool)                                        # numbers must not lie on top of each other
    boxes = []
    for i, f in enumerate(found, 1):
        x, y, bw, bh = f["box"]
        x0, y0, x1, y1 = (int(round(v)) for v in (ox + x * k - 5, oy + y * k - 5, ox + (x + bw) * k + 5, oy + (y + bh) * k + 5))
        cv2.rectangle(page, (x0, y0), (x1, y1), yellow, 1, cv2.LINE_AA)
        boxes.append((str(i), x0, y0, x1, y1))
    for text, x0, y0, x1, y1 in boxes:
        (tw, th), _ = cv2.getTextSize(text, font, 0.42, 1)
        for tx, ty in ((x1 + 2, y0 + th), (x0 - tw - 2, y0 + th), (x0, y0 - 3), (x0, y1 + th + 3), (x1 + 2, y1 + th), (x0 - tw - 2, y1 + th)):
            tx, ty = min(max(0, tx), cw - tw), min(max(th, ty), ch - 1)
            spot = (slice(max(0, ty - th - 1), ty + 2), slice(max(0, tx - 1), tx + tw + 1))
            if not taken[spot].any():
                taken[spot] = True
                cv2.putText(page, text, (tx, ty), font, 0.42, black, 3, cv2.LINE_AA)
                cv2.putText(page, text, (tx, ty), font, 0.42, yellow, 1, cv2.LINE_AA)
                break
    write_image(prefix + "_0.jpg", page, 92)
    write_image(prefix + "_1.jpg", small(healed), 92)
    sc = max(h, w) / DUST_REF
    t, gap, top = 112, 14, 20
    cols, rows = max(1, (cw - gap) // (2 * t + 3 + gap)), max(1, (ch - gap // 2) // (t + top + gap // 2))
    per = cols * rows
    pages = min(DUST_PAGES, -(-len(found) // per))
    for p in range(pages):
        page = np.full((ch, cw, 3), 38, np.uint8)
        for n, f in enumerate(found[p * per:(p + 1) * per]):
            x, y, bw, bh = f["box"]
            side = int(round(min(max(80 * sc, 1.35 * max(bw, bh)), h, w)))
            x0, y0 = int(np.clip(x + bw / 2 - side / 2, 0, w - side)), int(np.clip(y + bh / 2 - side / 2, 0, h - side))
            px, py = gap + (n % cols) * (2 * t + 3 + gap), gap // 2 + (n // cols) * (t + top + gap // 2)
            cv2.putText(page, str(p * per + n + 1), (px, py + 14), font, 0.48, yellow, 1, cv2.LINE_AA)
            for a, dx in ((rgb, 0), (healed, t + 3)):
                cut = _to_screen(a[y0:y0 + side, x0:x0 + side], cs)
                page[py + top:py + top + t, px + dx:px + dx + t] = cv2.resize(cut, (t, t), interpolation=cv2.INTER_AREA if side > t else cv2.INTER_CUBIC)
        write_image(f"{prefix}_{p + 2}.jpg", page, 92)
    return pages, min(len(found), pages * per)


def _read_job(path):
    """job file written by the Lightroom plug-in: UTF-8, one 'key=value' per line (paths may contain anything but
    line breaks), and  item=<input file><TAB><output folder><TAB><name for the outputs>  for every photo."""
    opts, items = {}, []
    with open(path, encoding="utf-8-sig") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            if not line.strip() or line.startswith("#"):
                continue
            key, _, val = line.partition("=")
            key = key.strip().lower()
            if key == "item":
                parts = val.split("\t")
                items.append((parts[0], parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else ""))
            else:
                opts[key] = val.strip()
    return opts, items


def _clean(text):
    return " ".join(str(text).replace("\t", " ").split())


def run_job(job_path):
    """python neg_convert.py --job job.txt : converts what the job file lists and writes a result file
    (one tab-separated line per photo: status, name, crop jpg, 16-bit tif, info, message). Used by the Lightroom plug-in."""
    global GAMMA_NEG, S_CURVE, SAT, HILITE, CROP_INSET, FIX_BLUE, AUTO_EXPOSURE, EXPOSURE, BLUE_SHIFT, TINT, INPUT_SPACE
    for stream in (sys.stdout, sys.stderr):                         # the log file is read as UTF-8 by the plug-in
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    opts, items = _read_job(job_path)

    def num(key, default, kind=float):
        try:
            return kind(opts[key]) if key in opts else default
        except ValueError:
            print(f"  WARNING: job option {key}={opts[key]!r} is not a number, using {default}")
            return default

    def flag(key, default):
        return opts[key].lower() in ("1", "true", "yes", "on") if key in opts else default

    GAMMA_NEG, S_CURVE, SAT = num("gamma", GAMMA_NEG), num("scurve", S_CURVE), num("sat", SAT)
    HILITE = num("hilite", HILITE)
    CROP_INSET, EXPOSURE, BLUE_SHIFT, TINT = num("inset", CROP_INSET, int), num("exposure", EXPOSURE), num("blue", BLUE_SHIFT), num("tint", TINT)
    FIX_BLUE, AUTO_EXPOSURE = flag("fixblue", True), flag("autoexp", True)
    INPUT_SPACE = opts.get("input", "auto") if opts.get("input", "auto") in ("auto", "srgb", "prophoto", "linear") else "auto"
    result_path = opts.get("result") or job_path + ".result"
    check, roll = flag("check", False), flag("roll", True)
    print(f"job: {len(items)} photo(s); gamma {GAMMA_NEG} s-curve {S_CURVE} sat {SAT} exposure {EXPOSURE:+} blue {BLUE_SHIFT:+} "
          f"tint {TINT:+} fix-blue {FIX_BLUE} auto-exposure {AUTO_EXPOSURE} roll {roll}")
    files = [i[0] for i in items]
    if FIX_BLUE and roll and files:
        print("\n== analysing all photos first (film colour model)")
        prepare_roll(files)
    rows = []
    for n, (inp, outdir, name) in enumerate(items, 1):
        print(f"\n[{n}/{len(items)}]", end="")
        stem = name or os.path.splitext(os.path.basename(inp))[0]
        folder = outdir or os.path.dirname(os.path.abspath(inp))
        crop, t16 = os.path.join(folder, f"{stem}_positive_crop.jpg"), os.path.join(folder, f"{stem}_positive_crop_16bit.tif")
        try:
            problems = process(inp, outdir or None, None, check, name=name or None)
            st = dict(LAST_STATS)
            if st.get("bits") == 8:
                problems.append("the photo was exported with 8 bits - colour precision is low (use a 16-bit TIFF)")
            info = f"{st.get('space', '')}; exposure {st.get('exposure', 0):+.1f}" + ("; blue reconstructed" if st.get("blue_fixed") else "")
            rows.append(("warn" if problems else "ok", stem, crop, t16 if os.path.exists(t16) else "", info, "; ".join(problems)))
        except Exception as e:
            print(f"  ERROR: {e}")
            rows.append(("fail", stem, "", "", "", str(e)))
    with open(result_path, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write("\t".join(_clean(x) for x in r) + "\n")
    print("\n==== summary ====")
    print(f"converted: {sum(r[0] != 'fail' for r in rows)} / {len(rows)}; result list: {result_path}")


def _curve_text(pts):
    return ",".join(str(int(v)) for v in pts)


def _ko_msg(text):
    """what the Lightroom panel shows for the engine's notes and errors: the common ones in Korean (the English original of an
    error stays in the engine log); anything unknown is passed on unchanged."""
    t = str(text)
    m = re.match(r"^(.*?) -> white balance / film base borrowed from the previous good frame$", t)
    if m:
        return _ko_msg(m.group(1)) + " → 앞 사진에서 잰 화이트밸런스·필름 베이스 값을 빌려 썼습니다 (같은 롤이면 괜찮습니다)."
    t2 = re.sub(r"; no earlier frame in this run to borrow the white balance from$", "", t)
    extra = " (앞 사진이 없어 화이트밸런스를 빌려 올 수도 없습니다.)" if t2 != t else ""
    t = t2
    if t.startswith("no perforations found"):
        return "필름 구멍(퍼포레이션)을 찾지 못했습니다. 사진의 위쪽이나 아래쪽 가장자리에 구멍이 6개 이상 보여야 합니다 (README 의 '촬영 조건')." + extra
    m = re.match(r"^only (\d+) perforations found \(need at least (\d+)\)$", t)
    if m:
        return f"필름 구멍이 {m.group(1)}개만 보입니다 ({m.group(2)}개 이상 필요). 위쪽이나 아래쪽 가장자리에 구멍이 더 보이게 찍어 주세요 (README 의 '촬영 조건')." + extra
    if t.startswith("could not measure the film base") or t.startswith("perforation colour could not") or t.startswith("film base colour could not"):
        return "구멍 사이의 필름 베이스 색을 재지 못했습니다. 위·아래 가장자리의 구멍과 구멍 사이 필름이 보여야 합니다." + extra
    if t.startswith("frame edges hardly visible"):
        return ("거의 검은 사진이라 프레임의 왼쪽 · 오른쪽 경계가 보이지 않습니다. 위 · 아래는 필름 구멍으로 맞췄지만 좌우 위치는 짐작한 것이니 확인해 주세요 "
                "(어긋나면 [프레임에 맞춰 자르기]를 끄고 라이트룸에서 직접 자르세요).")
    if t.startswith("frame detection failed"):
        return "프레임을 자동으로 찾지 못해 기본 비율로 잘랐습니다. Convert 탭의 [프레임에 맞춰 자르기]를 끄고 라이트룸에서 직접 자르세요."
    if t.startswith("frame box"):
        return "찾은 프레임 영역이 사진 안에 들어맞지 않습니다. [프레임에 맞춰 자르기]를 끄고 직접 자르세요."
    if t.startswith("no usable tonal range"):
        return "프레임 안에서 쓸 만한 명암 범위를 찾지 못했습니다 (빈 프레임이거나 프레임 위치가 틀렸을 수 있습니다)."
    if t.startswith("no camera profiles found"):
        return "라이트룸의 카메라 프로필 폴더를 찾지 못해 전용 프로필을 만들 수 없습니다."
    if t.startswith("unsupported TIFF layout"):
        return "라이트룸이 내보낸 TIFF 의 구조를 이 기능이 읽지 못합니다 " + t[len("unsupported TIFF layout "):]
    if t.startswith("the kept places belong to another picture"):
        return "먼지를 찾은 사진과 지금 사진의 크기가 다릅니다. 처음부터 다시 실행해 주세요."
    if t.startswith("the written file differs") or "No space left" in t or "Errno 13" in t or "Errno 28" in t:
        return "파일을 쓰지 못했습니다 (디스크 공간이나 폴더 쓰기 권한을 확인해 주세요): " + t
    if t.startswith("no pixels inside the frame box"):
        return "프레임 안에 분석할 화소가 없습니다. 프레임 위치가 틀렸을 수 있습니다."
    return t


def _blue_note(zero_fraction):
    """the warning for a picture whose blue channel sits at the bottom of Lightroom's render (0 or next to it) in part of the frame"""
    return (f"파랑 채널이 라이트룸 렌더에서 사진의 {zero_fraction * 100:.0f}% 만큼 바닥(0)에 눌렸습니다 (그 부분은 색 정보가 없습니다). "
            "밝은 부분의 색이 정확하지 않을 수 있습니다. 필름이 진할 때 라이트룸 기본 프로필에서 생기는 일이며, "
            "Convert 탭의 \"전용 카메라 프로필 사용\" 을 켜고 프로필을 설치하면 (설치 뒤 라이트룸 다시 시작) 대부분 사라집니다.")


def run_lr_job(job_path):
    """python neg_convert.py --job job.txt  with  mode=fit | refit | looks | identify   (Lightroom develop-settings mode).
    fit      item=<neutral render><TAB><id>         analyse the render, keep the analysis in cachedir, answer with curves + crop
             undo=0: the render has no profile tone curve (not a RAW, or a straight-line camera profile)
    refit    item=<id>                              same look parameters changed: curves from the kept analysis (no image needed)
    looks    item=<id><TAB><out jpg><TAB><name=value;name=value...>   small pictures of one photo in different looks (the presets):
                                                    the values count for this item, everything else comes from the job
    identify item=<render before><TAB><render after><TAB><id>
                                                    which tone-curve axis / interpolation did Lightroom really use? (compares
                                                    the render made after the curves were applied with what each assumption predicts)
    wb       item=<render><TAB><id>                 is the film base neutral in this render? temp= tint= ev= : how it was rendered; hist= the
                                                    earlier tries ("temp,tint,ev,r,g,b;..."); loose=1: limits for a photo that uses its roll's values
    view     item=<picture><TAB><out jpg>          turn the picture (rot=0|90|180|270 clockwise) and fit it into pw x ph
                                                    (pw2= ph2=: the canvas for pictures that stand upright after turning)
    profiles item=<folder><TAB><installed><TAB><dng>    write our straight-line camera profile for every camera Lightroom knows into the folder, except the
                                                    ones already in the folder `installed`; dng (or empty): a DNG photo whose own camera is added
    straight item=<render><TAB><render +1 EV><TAB><id>   does the render follow the light in a straight line (= is that profile at work)?
    dust     item=<finished picture, 16-bit TIFF><TAB><prefix of the pictures><TAB><id>   find dust (strength=weak|normal|strong), write what the window
                                                    shows (pw= ph=) and keep the places in cachedir
    dustsave item=<the same TIFF><TAB><new TIFF><TAB><id>   heal them, except the numbers in skip= , and save a copy
    (mode=preview is the same as refit.) With  out=<jpg>  fit/refit also write a preview picture of the result
    (pw= ph= canvas size, rot= turn, autocrop=0|1, kind=cubic|linear|pchip, sat=): used by the plug-in's panel.
    result file, one tab-separated line per item:
       fit/refit : id, ok|fail, message, left,top,right,bottom, R curve, G curve, B curve, info [, preview path, its size WxH]
       view, looks : out jpg, ok|fail, message, out jpg, its size WxH
       wb        : id, ok|fail, message, done|next, temp, tint, ev (next try, or the best one so far when done), this try "temp,tint,ev,r,g,b"
       profiles  : folder, ok|fail, message, files written, cameras covered in all
       straight  : id, ok|fail, message, 1|0, largest deviation (stops)
       dust      : id, ok|fail, message, places found, pages with close-ups, places shown there
       dustsave  : id, ok|fail, message, places healed, file
       identify  : id, ok|fail, message, axis, interpolation, error with that, error with the default (sRGB axis, cubic)"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    opts, items = _read_job(job_path)
    mode = opts.get("mode", "fit")
    cachedir = opts.get("cachedir") or os.path.dirname(os.path.abspath(job_path))
    os.makedirs(cachedir, exist_ok=True)
    result_path = opts.get("result") or job_path + ".result"

    def fnum(key, default, o=opts):
        try:
            return float(o[key]) if key in o else default
        except ValueError:
            return default

    def look_of(o):
        """the look parameters in a set of job options (arguments of lr_curves)"""
        tone = dict(TONE_DEFAULTS)
        for key in ("bright", "lights", "darks", "whites", "blacks", "fade", "softhi", "softlo", "hirange", "shrange"):
            tone[key] = fnum(key, TONE_DEFAULTS[key], o)
        for key in ("md", "hi", "sh"):
            tone[key] = tuple(fnum(key + ch, 0.0, o) for ch in "rgb")
        return dict(gamma=fnum("gamma", GAMMA_NEG, o), scurve=fnum("scurve", S_CURVE, o), hilite=fnum("hilite", HILITE, o), exposure=fnum("exposure", EXPOSURE, o),
                    tone=(None if tone_is_neutral(tone) else tone), wclip=fnum("wclip", 0.0, o), bclip=fnum("bclip", 0.0, o),
                    border=(fnum("border", -1.0, o) if "border" in o else None),
                    blue=fnum("blue", BLUE_SHIFT, o), tint=fnum("tint", TINT, o),
                    autoexp=o.get("autoexp", "1").lower() in ("1", "true", "yes", "on"), axis=(o.get("axis") if o.get("axis") in ("srgb", "g22", "g18", "g24", "lin") else "srgb"))

    if opts.get("mode") == "preview":
        opts["mode"] = mode = "refit"
    kind = opts.get("kind", "cubic") if opts.get("kind", "cubic") in ("cubic", "linear", "pchip") else "cubic"
    out_path = opts.get("out", "")
    canvas = (int(fnum("pw", 520)), int(fnum("ph", 340)))
    upright = (int(fnum("pw2", 0)), int(fnum("ph2", 0)))
    if min(upright) < 16:
        upright = None
    rot = int(fnum("rot", 0))
    use_crop = opts.get("autocrop", "1").lower() in ("1", "true", "yes", "on")
    look = look_of(opts)
    global INPUT_SPACE
    INPUT_SPACE = opts.get("input", "auto") if opts.get("input", "auto") in ("auto", "srgb", "prophoto", "linear") else "auto"
    print(f"lightroom job: mode {mode}, {len(items)} item(s), look {look}")
    rows = []
    for n, it in enumerate(items, 1):
        try:
            if mode == "fit":
                path, pid = it[0], (it[1] if len(it) > 1 and it[1] else str(n))
                print(f"\n[{n}/{len(items)}] analysing {path}")
                cache = lr_analyse(path, inset_frac=fnum("inset", 0.0035), undo=opts.get("undo", "1") != "0")
                np.savez(os.path.join(cachedir, f"analysis_{pid}.npz"), **cache)
            elif mode == "refit":
                pid = it[0]
                cache = _kept_analysis(os.path.join(cachedir, f"analysis_{pid}.npz"))
            elif mode == "wb":
                path, pid = it[0], (it[1] if len(it) > 1 and it[1] else str(n))
                rgb = measure_base(path)
                hist = []
                for part in opts.get("hist", "").split(";"):
                    v = [float(x) for x in part.split(",")] if part.strip() else []
                    if len(v) == 6:
                        hist.append((v[0], v[1], v[2], tuple(v[3:])))
                cur = (fnum("temp", WB_START[0]), fnum("tint", WB_START[1]), fnum("ev", 0.0), tuple(float(x) for x in rgb))
                hist.append(cur)
                straight = opts.get("undo", "1") == "0"
                done = wb_state(*cur, loose=opts.get("loose", "0") == "1", straight=straight)
                nxt = cur[:3] if done else wb_next(hist, straight)
                if not done and all(abs(a - b) < 0.5 * q for a, b, q in zip(nxt, cur[:3], (4, 1, 0.1))):
                    done, nxt = True, cur[:3]                       # at the end of Lightroom's scale: no better value exists
                err = wb_residual(rgb)
                print(f"  film base {np.round(rgb, 4).tolist()} at {cur[:3]}: R/B {err[0]:+.3f} G {err[1]:+.3f} -> {'done' if done else 'next'} {nxt}")
                rows.append((pid, "ok", f"film base R/B {err[0]:+.3f} G {err[1]:+.3f} level {rgb[1]:.3f}", "done" if done else "next",
                             f"{nxt[0]:.0f}", f"{nxt[1]:.0f}", f"{nxt[2]:.2f}", ",".join(f"{x:.6g}" for x in cur[:3] + cur[3])))
                continue
            elif mode == "profiles":                              # our camera profile for all cameras: item=<folder><TAB><installed><TAB><dng>
                made, total = make_all_profiles(it[0], it[1], it[2])
                if not total:
                    raise RuntimeError("no camera profiles found")
                print(f"  camera profiles written: {made}, cameras covered: {total}")
                rows.append((it[0], "ok", "", str(made), str(total)))
                continue
            elif mode == "straight":                              # is our profile at work? item=<render><TAB><render one stop brighter><TAB><id>
                good, worst, n_ = straight_check(it[0], it[1])
                print(f"  straight line: {good}, largest deviation {worst:.2f} stops in {n_} steps")
                rows.append((it[2] or "check", "ok", "", "1" if good else "0", f"{worst:.3f}"))
                continue
            elif mode == "dust":                                  # item=<finished picture><TAB><prefix of the pictures to write><TAB><id>
                pid = it[2] or str(n)
                rgb = read_tiff16(it[0])
                strength = opts.get("strength") if opts.get("strength") in DUST_LEVELS else "normal"
                labels, found = find_dust(rgb, strength)
                healed, changed = heal_dust(rgb, labels)
                np.savez_compressed(os.path.join(cachedir, f"dust_{pid}.npz"), labels=labels.astype(np.uint16), shape=np.array(rgb.shape))
                pages, shown = dust_pictures(rgb, healed, found, detect_colourspace(it[0], rgb.dtype), it[1], canvas)
                print(f"  dust ({strength}): {len(found)} places, {changed.mean() * 100:.3f}% of the picture")
                rows.append((pid, "ok", "", str(len(found)), str(pages), str(shown)))
                continue
            elif mode == "dustsave":                              # item=<the same picture><TAB><file to write><TAB><id>
                pid = it[2] or str(n)
                rgb = read_tiff16(it[0])
                kept = np.load(os.path.join(cachedir, f"dust_{pid}.npz"))
                if tuple(kept["shape"]) != rgb.shape:
                    raise RuntimeError("the kept places belong to another picture")
                labels = kept["labels"].astype(np.int32)
                skip = {int(v) for v in re.findall(r"\d+", opts.get("skip", ""))}
                healed, changed = heal_dust(rgb, labels, skip)
                save_healed(it[0], it[1], healed, changed)
                count = len(set(range(1, int(labels.max()) + 1)) - skip)
                print(f"  {count} places healed -> {it[1]}")
                rows.append((pid, "ok", "", str(count), it[1]))
                continue
            elif mode == "looks":                                 # item=<id><TAB><out jpg><TAB><name=value;...>
                cache = _kept_analysis(os.path.join(cachedir, f"analysis_{it[0]}.npz"))
                own = dict(opts, **dict(x.split("=", 1) for x in it[2].split(";") if "=" in x))
                res = lr_curves(cache, **look_of(own))
                page = lr_preview(cache, res, look["axis"], kind, fnum("sat", 1.0, own), use_crop, canvas, rot, upright)
                write_image(it[1], page, 88)
                rows.append((it[1], "ok", "", it[1], f"{page.shape[1]}x{page.shape[0]}"))
                continue
            elif mode == "view":                                  # turn / letter-box a picture file: item=<in><TAB><out>
                page = view_image(it[0], canvas, rot, upright)
                write_image(it[1], page)
                rows.append((it[1], "ok", "", it[1], f"{page.shape[1]}x{page.shape[0]}"))
                continue
            elif mode == "identify":
                p0, p1, pid = it[0], it[1], (it[2] if len(it) > 2 and it[2] else str(n))
                import json
                last = json.load(open(os.path.join(cachedir, f"last_{pid}.json")))
                lins = []
                for pp in (p0, p1):
                    bgr = read_image(pp)
                    mx = {np.dtype(np.uint8): 255.0, np.dtype(np.uint16): 65535.0}.get(bgr.dtype, 1.0)
                    cs = detect_colourspace(pp, bgr.dtype)
                    lins.append(cs.decode(np.maximum(bgr[..., ::-1].astype(np.float32) / mx, 0.0)).astype(np.float64))
                if lins[0].shape != lins[1].shape:
                    raise RuntimeError(f"the two renders differ in size {lins[0].shape} vs {lins[1].shape}")
                best_axis, best_kind, table = lr_identify(lins[0], lins[1], last["curves"])
                rows.append((pid, "ok", f"identified from {lins[0].shape[1]}x{lins[0].shape[0]} renders", best_axis, best_kind,
                             f"{table[(best_axis, best_kind)]:.3f}", f"{table[('srgb', 'cubic')]:.3f}"))
                print(f"  axis {best_axis}/{best_kind}: error {table[(best_axis, best_kind)]:.3f} (sRGB/cubic: {table[('srgb', 'cubic')]:.3f})")
                continue
            else:
                raise RuntimeError(f"unknown mode {mode!r}")
            res = lr_curves(cache, **look)
            import json
            json.dump(dict(curves=res["curves"], axis=look["axis"]), open(os.path.join(cachedir, f"last_{pid}.json"), "w"))
            notes = [_ko_msg(x) for x in cache["problems"]]
            bz = float(cache["blue_zero"])
            if bz > 0.03:
                notes.append(_blue_note(bz))
            info = (f"exposure {res['gain_stops']:+.1f}; fit error {res['fit_error']:.1f}; points {res['points']}; {cache['space']}; "
                    f"blue lost {bz * 100:.1f}%; levels lo {np.round(res['lo'], 3).tolist()} hi {np.round(res['hi'], 3).tolist()} bend {np.round(res['bend'], 3).tolist()}; "
                    f"profile curve {'undone' if bool(cache['undo']) else 'none'}; "
                    f"light {np.round(cache['perf'], 4).tolist()} base {np.round(cache['base'], 4).tolist()}; frame {np.round(cache['box'], 3).tolist()}")
            c = res["crop"]
            row = (pid, "ok", "; ".join(notes), ",".join(f"{v:.5f}" for v in c),
                   _curve_text(res["curves"]["R"]), _curve_text(res["curves"]["G"]), _curve_text(res["curves"]["B"]), info)
            if out_path:                                          # preview picture for the plug-in's panel
                page = lr_preview(cache, res, look["axis"], kind, fnum("sat", 1.0), use_crop, canvas, rot, upright)
                write_image(out_path, page)
                row = row + (out_path, f"{page.shape[1]}x{page.shape[0]}")
            rows.append(row)
            print(f"  curves {res['points']} points, exposure {res['gain_stops']:+.1f}, crop {tuple(round(v, 3) for v in c)}")
        except Exception as e:
            print(f"  ERROR: {e}")
            pid = it[1] if (mode == "fit" and len(it) > 1) else (it[2] if (mode == "identify" and len(it) > 2) else (it[0] if it else "?"))
            rows.append((pid, "fail", _ko_msg(e)))
    with open(result_path + ".part", "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write("\t".join(_clean(x) for x in r) + "\n")
    os.replace(result_path + ".part", result_path)                # it appears complete: the panel may be waiting for it
    print(f"\nresult list: {result_path}")


_KEPT = {}


def _kept_analysis(path):
    """the analysis of the photo being adjusted; read once, then from memory (an engine that stays running, see serve)"""
    st = os.stat(path)
    key = (path, st.st_mtime_ns, st.st_size)
    if _KEPT.get("key") != key:
        _KEPT.clear()
        _KEPT.update(key=key, cache=dict(np.load(path, allow_pickle=False)))
    return _KEPT["cache"]


def serve(folder, idle=900.0):
    """python neg_convert.py --serve <folder> : stays running and answers the panel's preview jobs at once (starting Python and loading the
    libraries takes longer than the calculation). The panel writes <n>.job (the same lines as a --job file, the last one is end=1) into the folder.
    Ends when a file `quit` appears, when the folder is gone, or after `idle` seconds without a job."""
    import time
    folder = os.path.abspath(folder)
    os.makedirs(folder, exist_ok=True)
    ready, stop = os.path.join(folder, "ready"), os.path.join(folder, "quit")
    log = open(os.path.join(folder, "log.txt"), "w", encoding="utf-8", errors="replace")
    sys.stdout = sys.stderr = log
    with open(ready + ".part", "w", encoding="ascii") as f:
        f.write(str(os.getpid()))
    os.replace(ready + ".part", ready)
    last = time.monotonic()
    try:
        while os.path.isdir(folder) and not os.path.exists(stop) and time.monotonic() - last < idle:
            jobs = []
            for name in os.listdir(folder):
                if name.endswith(".job") and name[:-4].isdigit():
                    try:
                        with open(os.path.join(folder, name), encoding="utf-8-sig") as f:
                            if f.read().rstrip().endswith("end=1"):      # written completely
                                jobs.append((int(name[:-4]), os.path.join(folder, name)))
                    except OSError:
                        pass
            if not jobs:
                time.sleep(0.01 if time.monotonic() - last < 20 else 0.05)
                continue
            for _, path in sorted(jobs):
                log.seek(0)
                log.truncate()
                try:
                    run_lr_job(path)
                except Exception:
                    import traceback
                    traceback.print_exc()
                log.flush()
                try:
                    os.remove(path)
                except OSError:
                    pass
            last = time.monotonic()
    finally:
        sys.stdout = sys.stderr = None
        log.close()
        if os.path.isdir(folder):
            for name in os.listdir(folder):
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    pass
            try:
                os.rmdir(folder)
            except OSError:
                pass


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--serve":
        serve(sys.argv[2])
        return
    if len(sys.argv) >= 3 and sys.argv[1] == "--job":
        try:
            (run_lr_job if any(l.startswith("mode=") for l in open(sys.argv[2], encoding="utf-8-sig").read().splitlines()) else run_job)(sys.argv[2])
        except Exception:
            import traceback
            traceback.print_exc()
            sys.exit(1)
        return
    global GAMMA_NEG, S_CURVE, SAT, HILITE, CROP_INSET, DEV_THRESHOLD, FIX_BLUE
    global AUTO_EXPOSURE, EXPOSURE, BLUE_SHIFT, TINT, INPUT_SPACE, RAW_BACKEND, DARKTABLE_CLI
    ap = argparse.ArgumentParser(description="Colour negative scan -> positive")
    ap.add_argument("inputs", nargs="+", help="scan file(s); wildcards allowed")
    ap.add_argument("--outdir", help="output folder (default: next to each input)")
    ap.add_argument("--box", nargs=4, type=int, metavar=("X0", "Y0", "X1", "Y1"),
                    help="set the frame manually instead of auto-detecting it")
    ap.add_argument("--check", action="store_true",
                    help="also save <name>_check.jpg with the detected frame (green) and perforations (magenta)")
    ap.add_argument("--gamma", type=float, default=GAMMA_NEG, help="lower = more contrast (default 0.85)")
    ap.add_argument("--scurve", type=float, default=S_CURVE, help="0 = none (default 0.12)")
    ap.add_argument("--sat", type=float, default=SAT, help="saturation (default 1.0)")
    ap.add_argument("--hilite", type=float, default=HILITE,
                    help="highlights: negative pulls them down (Fuji Frontier-like is about -0.09), positive lifts (default 0)")
    ap.add_argument("--inset", type=int, default=CROP_INSET, help="px trimmed inside the frame edge (default 20)")
    ap.add_argument("--threshold", type=float, default=DEV_THRESHOLD,
                    help="no longer used (the frame is placed from the perforations)")
    ap.add_argument("--no-fix-blue", action="store_true",
                    help="do not reconstruct the blue channel where it was lost (blue/lavender highlights may appear)")
    ap.add_argument("--no-roll", action="store_true",
                    help="fit the blue model on each file separately instead of on all files of the same film")
    ap.add_argument("--input", choices=("auto", "srgb", "prophoto", "linear"), default=INPUT_SPACE,
                    help="colour space of the scans: auto = read the TIFF's profile (default), or force sRGB / ProPhoto / "
                         "linear (no gamma, sRGB primaries)")
    ap.add_argument("--raw-backend", choices=("auto", "rawpy", "darktable"), default=RAW_BACKEND,
                    help="camera RAW decoder: auto = rawpy if it loads, otherwise darktable-cli (default)")
    ap.add_argument("--darktable", metavar="PATH", default=DARKTABLE_CLI,
                    help="darktable-cli.exe (or the darktable folder); not needed when it is found automatically")
    ap.add_argument("--exposure", type=float, default=EXPOSURE, help="extra exposure in stops (default 0)")
    ap.add_argument("--no-auto-exposure", action="store_true",
                    help="do not lift dark frames automatically (the old behaviour)")
    ap.add_argument("--blue", type=float, default=BLUE_SHIFT,
                    help="colour balance: stops of blue, + = bluer/cooler, - = yellower/warmer (default 0)")
    ap.add_argument("--tint", type=float, default=TINT,
                    help="colour balance: stops of green, + = greener, - = more magenta (default 0)")
    a = ap.parse_args()
    GAMMA_NEG, S_CURVE, SAT, CROP_INSET, DEV_THRESHOLD = a.gamma, a.scurve, a.sat, a.inset, a.threshold
    HILITE = a.hilite
    FIX_BLUE = not a.no_fix_blue
    AUTO_EXPOSURE, EXPOSURE, BLUE_SHIFT, TINT = not a.no_auto_exposure, a.exposure, a.blue, a.tint
    INPUT_SPACE = a.input
    RAW_BACKEND, DARKTABLE_CLI = a.raw_backend, a.darktable

    failed, flagged = [], []
    files = expand(a.inputs)
    if FIX_BLUE and not a.no_roll and files:
        print("\n== analysing all files first (film colour model)")
        prepare_roll(files, a.box)
    for n, f in enumerate(files, 1):
        print(f"\n[{n}/{len(files)}]", end="")
        try:
            if process(f, a.outdir, a.box, a.check):
                flagged.append(f)
        except Exception as e:          # keep going with the other files
            failed.append(f)
            print(f"  ERROR: {e}")
    print("\n==== summary ====")
    print(f"converted: {len(files) - len(failed)} / {len(files)}")
    for f in flagged:
        print("  look at this one (see WARNING above):", f)
    for f in failed:
        print("  FAILED, no file written:", f)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
