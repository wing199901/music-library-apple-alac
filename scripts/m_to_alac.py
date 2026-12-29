#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lossless -> parallel ALAC tree + cover embed. One CLI for bulk overlay and Lidarr.

Bulk: walk MASTER_ROOT to ALAC_ROOT (same relative paths). Prefer .flac.
Lidarr: On Release Import / On Upgrade via env or CLI flags.

Windows: py scripts/m_to_alac.py
Docker:  python3 /scripts/m_to_alac.py
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.0.0"
CAA_UA = (
    "music-library-apple-alac/%s "
    "(https://github.com/wing199901/music-library-apple-alac)" % VERSION
)
DEFAULT_CAA_URL = "https://coverartarchive.org/release/%s/front"
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

SKIP_DIR_NAMES = {
    "system volume information",
    "$recycle.bin",
    "recycler",
    ".trash",
    ".trashes",
    "#recycle",
    "@eadir",
    ".spotlight-v100",
    ".fseventsd",
}

FLAC_EXT = {".flac"}
LOSSLESS_EXT = {
    ".flac",
    ".dsf",
    ".dff",
    ".tak",
    ".ape",
    ".wav",
    ".wv",
    ".aiff",
    ".aif",
    ".w64",
    ".tta",
}
LOSSY_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".mp4", ".mpc"}

LIDARR_ART_NAMES = {
    "cover.jpg",
    "cover.jpeg",
    "cover.png",
    "cover.webp",
    "cover.bmp",
    "folder.jpg",
    "folder.jpeg",
    "folder.png",
    "folder.webp",
    "folder.bmp",
    "poster.jpg",
    "poster.jpeg",
    "poster.png",
    "poster.webp",
    "fanart.jpg",
    "fanart.jpeg",
    "fanart.png",
    "fanart.webp",
    "banner.jpg",
    "banner.jpeg",
    "banner.png",
    "banner.webp",
    "disc.jpg",
    "disc.jpeg",
    "disc.png",
    "disc.webp",
    "front.jpg",
    "front.jpeg",
    "front.png",
    "front.webp",
    "back.jpg",
    "back.jpeg",
    "back.png",
    "back.webp",
    "album.jpg",
    "album.jpeg",
    "album.png",
    "album.webp",
    "albumart.jpg",
    "albumart.jpeg",
    "albumart.png",
    "albumartsmall.jpg",
    "artwork.jpg",
    "artwork.jpeg",
    "artwork.png",
    "artwork.webp",
    "scan.jpg",
    "scan.jpeg",
    "scan.png",
    "logo.jpg",
    "logo.jpeg",
    "logo.png",
    "clearlogo.png",
    "clearlogo.jpg",
}

# Process config set by main(); None until then so import stays side-effect free.
CFG = None

CONVERT_OK = 0
CONVERT_SKIP = 0
CONVERT_FAIL = 0
OUTSIDE_MASTER = 0
COVER_OK = 0
COVER_SKIP = 0
COVER_NONE = 0
COVER_FAIL = 0


class Config(object):
    def __init__(
        self,
        master_root,
        alac_root,
        log_file,
        ffmpeg,
        ffprobe,
        curl_bin,
        cover_art_archive,
        release_mbid,
        work_dir,
        quiet,
        caa_url,
    ):
        self.master_root = Path(master_root)
        self.alac_root = Path(alac_root)
        self.log_file = Path(log_file) if log_file else None
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.curl_bin = curl_bin
        self.cover_art_archive = cover_art_archive
        self.release_mbid = release_mbid or ""
        self.work_dir = Path(work_dir) if work_dir else None
        self.quiet = quiet
        self.caa_url = caa_url


def default_master_root():
    """Platform default MASTER_ROOT when env/argv are unset."""
    if os.name == "nt":
        return Path("M:\\")
    return Path("/music")


def default_alac_root():
    """Platform default ALAC_ROOT when env/argv are unset."""
    if os.name == "nt":
        return Path("D:\\Music-ALAC")
    return Path("/music-alac")


def env_first(*names):
    for name in names:
        val = os.environ.get(name)
        if val is not None and str(val).strip() != "":
            return val
    return ""


def is_lossy(path):
    return Path(path).suffix.lower() in LOSSY_EXT


def is_lossless(path):
    return Path(path).suffix.lower() in LOSSLESS_EXT


def should_skip_dir(name):
    n = name.lower()
    return n in SKIP_DIR_NAMES or n.startswith(".")


def is_uuid(value):
    return bool(value) and UUID_RE.match(str(value)) is not None


def is_lidarr_art_name(name):
    return name.lower() in LIDARR_ART_NAMES


def parse_added_track_paths(raw):
    if not raw:
        return []
    return [p for p in str(raw).split("|") if p]


def lidarr_event(cli_event):
    if cli_event:
        return cli_event
    return env_first("lidarr_eventtype", "Lidarr_EventType")


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = "%s %s" % (ts, msg)
    quiet = bool(CFG and CFG.quiet)
    if not quiet:
        print(line, file=sys.stderr, flush=True)
    log_path = CFG.log_file if CFG else None
    if log_path:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def die(msg, code=1):
    log("ERROR %s" % msg)
    sys.exit(code)


def ffmpeg_bin():
    if CFG:
        return CFG.ffmpeg
    return env_first("FFMPEG") or "ffmpeg"


def ffprobe_bin():
    if CFG:
        return CFG.ffprobe
    return env_first("FFPROBE") or "ffprobe"


def _resolved(path):
    return Path(path).expanduser().resolve()


def under_root(path, root):
    try:
        _resolved(path).relative_to(_resolved(root))
        return True
    except (ValueError, OSError):
        return False


def dest_for_source(src, master_root, alac_root):
    src = Path(src)
    master = Path(master_root)
    alac = Path(alac_root)
    rel = None
    try:
        rel = _resolved(src).relative_to(_resolved(master))
    except (ValueError, OSError):
        try:
            rel = src.relative_to(master)
        except ValueError:
            return None
    return alac / rel.parent / (src.stem + ".m4a")


def prefer_source(src):
    src = Path(src)
    flac = src.with_suffix(".flac")
    if flac.is_file():
        return flac
    return src


def needs_convert(src, dest):
    dest = Path(dest)
    src = Path(src)
    if not dest.is_file() or dest.stat().st_size == 0:
        return True
    try:
        return src.stat().st_mtime > dest.stat().st_mtime
    except OSError:
        return True


def collect_sources(src_root):
    """Map (parent_rel, stem) -> Path, preferring .flac; never lossy."""
    src_root = Path(src_root)
    chosen = {}
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames[:] = [d for d in dirnames if not should_skip_dir(d)]
        parent = Path(dirpath)
        try:
            rel_parent = parent.relative_to(src_root)
        except ValueError:
            continue
        by_stem = {}
        for fn in filenames:
            p = parent / fn
            ext = p.suffix.lower()
            if ext in LOSSY_EXT:
                continue
            if ext not in LOSSLESS_EXT:
                continue
            by_stem.setdefault(p.stem, []).append(p)
        for stem, paths in by_stem.items():
            flacs = [p for p in paths if p.suffix.lower() in FLAC_EXT]
            pick = sorted(flacs)[0] if flacs else sorted(paths)[0]
            chosen[(str(rel_parent), stem)] = pick
    return chosen


def has_video_stream(path):
    cmd = [
        ffprobe_bin(),
        "-v",
        "error",
        "-select_streams",
        "v",
        "-show_entries",
        "stream=index",
        "-of",
        "csv=p=0",
        str(path),
    ]
    try:
        out = subprocess.run(
            cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
        )
        return bool((out.stdout or "").strip())
    except OSError:
        return False


def image_area(path):
    cmd = [
        ffprobe_bin(),
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=p=0:s=x",
        str(path),
    ]
    try:
        out = subprocess.run(
            cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
        )
        dim = (out.stdout or "").strip()
        if "x" not in dim:
            return 0
        w, h = dim.split("x", 1)
        if w.isdigit() and h.isdigit():
            return int(w) * int(h)
    except OSError:
        return 0
    return 0


def file_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def pick_larger_image(paths):
    best = None
    best_area = -1
    best_size = -1
    for p in paths:
        p = Path(p)
        if not p.is_file():
            continue
        area = image_area(p)
        sz = file_size(p)
        if area > best_area or (area == best_area and sz > best_size):
            best = p
            best_area = area
            best_size = sz
    return best


def pick_folder_cover(album_dir):
    """Steps 2-4: cover.jpg, folder.jpg, then named Lidarr art (larger wins)."""
    album_dir = Path(album_dir)
    for name in ("cover.jpg", "Cover.jpg"):
        p = album_dir / name
        if p.is_file():
            return "cover.jpg", p
    for name in ("folder.jpg", "Folder.jpg"):
        p = album_dir / name
        if p.is_file():
            return "folder.jpg", p
    cands = []
    try:
        for p in album_dir.iterdir():
            if p.is_file() and is_lidarr_art_name(p.name):
                cands.append(p)
    except OSError:
        pass
    winner = pick_larger_image(cands)
    if winner is not None:
        return "folder-art", winner
    return "none", None


def extract_embedded_pic(src, dest):
    cmd = [
        ffmpeg_bin(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(src),
        "-an",
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-c:v",
        "mjpeg",
        "-q:v",
        "2",
        "-f",
        "image2",
        str(dest),
    ]
    try:
        r = subprocess.run(cmd, check=False, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return r.returncode == 0 and Path(dest).is_file() and Path(dest).stat().st_size > 0
    except OSError:
        return False


def read_release_mbid_from_tags(src):
    cmd = [
        ffprobe_bin(),
        "-v",
        "error",
        "-show_entries",
        "format_tags",
        "-of",
        "default=nw=1",
        str(src),
    ]
    try:
        out = subprocess.run(
            cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
        )
    except OSError:
        return ""
    for line in (out.stdout or "").splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.startswith("TAG:"):
            key = key[4:]
        key_l = key.strip().lower()
        if key_l in (
            "musicbrainz_albumid",
            "musicbrainz album id",
            "musicbrainz_releaseid",
            "musicbrainz release id",
        ):
            if is_uuid(val.strip()):
                return val.strip()
    return ""


def resolve_release_mbid(src):
    if CFG and is_uuid(CFG.release_mbid):
        return CFG.release_mbid
    env_id = env_first(
        "lidarr_albumrelease_mbid", "Lidarr_AlbumRelease_MBId", "RELEASE_MBID"
    )
    if is_uuid(env_id):
        return env_id
    tag_id = read_release_mbid_from_tags(src)
    if is_uuid(tag_id):
        return tag_id
    return ""


def fetch_cover_art_archive(mbid, dest):
    url_tmpl = (CFG.caa_url if CFG else None) or env_first("CAA_RELEASE_URL") or DEFAULT_CAA_URL
    try:
        url = url_tmpl % mbid
    except (TypeError, ValueError):
        url = url_tmpl.replace("{0}", mbid).replace("%s", mbid)
    dest = Path(dest)
    curl_bin = (CFG.curl_bin if CFG else None) or env_first("CURL_BIN")
    if curl_bin:
        cmd = [
            curl_bin,
            "-fsSL",
            "-A",
            CAA_UA,
            "--max-time",
            "30",
            "-o",
            str(dest),
            url,
        ]
        try:
            r = subprocess.run(cmd, check=False)
            return r.returncode == 0 and dest.is_file() and dest.stat().st_size > 0
        except OSError:
            return False
    req = urllib.request.Request(url, headers={"User-Agent": CAA_UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
        if not data:
            return False
        dest.write_bytes(data)
        return dest.is_file() and dest.stat().st_size > 0
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        return False


def find_cover(src):
    """Return (kind, path). kind: embedded, cover.jpg, folder.jpg, folder-art, cover-art-archive, none."""
    src = Path(src)
    album_dir = src.parent
    work = CFG.work_dir if CFG and CFG.work_dir else Path(tempfile.gettempdir())

    if has_video_stream(src):
        pic = work / ("embedded-%s-%s.jpg" % (src.stem, os.getpid()))
        if extract_embedded_pic(src, pic):
            return "embedded", pic

    kind, path = pick_folder_cover(album_dir)
    if kind != "none":
        return kind, path

    enabled = True if CFG is None else CFG.cover_art_archive
    env_caa = env_first("COVER_ART_ARCHIVE")
    if env_caa != "" and CFG is None:
        enabled = env_caa != "0"
    if enabled:
        mbid = resolve_release_mbid(src)
        if is_uuid(mbid):
            caa = work / ("caa-%s.jpg" % mbid)
            if not (caa.is_file() and caa.stat().st_size > 0):
                if not fetch_cover_art_archive(mbid, caa):
                    try:
                        caa.unlink()
                    except OSError:
                        pass
            if caa.is_file() and caa.stat().st_size > 0:
                return "cover-art-archive", caa
            log("COVER_CAA_MISS mbid=%s src=%s" % (mbid, src))
        else:
            log("COVER_CAA_SKIP no MusicBrainz Release ID for %s" % src)

    return "none", None


def assert_dest_safe(dest):
    dest = Path(dest)
    if under_root(dest, CFG.master_root):
        log("REFUSE would write ALAC inside MASTER_ROOT dest=%s master=%s" % (dest, CFG.master_root))
        return False
    if not under_root(dest, CFG.alac_root):
        log("REFUSE dest not under ALAC_ROOT dest=%s alac=%s" % (dest, CFG.alac_root))
        return False
    return True


def convert_one(src, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Same-volume temp; *.partial.m4a + -f mp4 (plain .m4a.partial fails the muxer).
    partial = dest.with_name(dest.stem + ".partial.m4a")
    if partial.exists():
        try:
            partial.unlink()
        except OSError:
            pass
    cmd = [
        ffmpeg_bin(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(src),
        "-map",
        "0:a:0",
        "-map_metadata",
        "0",
        "-vn",
        "-c:a",
        "alac",
        "-f",
        "mp4",
        str(partial),
    ]
    try:
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
        if not partial.is_file() or partial.stat().st_size == 0:
            if partial.exists():
                partial.unlink()
            return False
        os.replace(str(partial), str(dest))
        return True
    except (subprocess.CalledProcessError, OSError) as exc:
        log("CONV_FAIL detail=%s" % exc)
        if partial.exists():
            try:
                partial.unlink()
            except OSError:
                pass
        return False


def embed_cover(dest, cover):
    dest = Path(dest)
    tmp = dest.with_name(dest.stem + ".embed.partial.m4a")
    if tmp.exists():
        try:
            tmp.unlink()
        except OSError:
            pass
    cmd = [
        ffmpeg_bin(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(dest),
        "-i",
        str(cover),
        "-map",
        "0:a:0",
        "-map",
        "1:0",
        "-map_metadata",
        "0",
        "-c:a",
        "copy",
        "-c:v:0",
        "mjpeg",
        "-disposition:v:0",
        "attached_pic",
        "-f",
        "mp4",
        str(tmp),
    ]
    try:
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
        if not tmp.is_file() or tmp.stat().st_size == 0:
            if tmp.exists():
                tmp.unlink()
            return False
        os.replace(str(tmp), str(dest))
        return True
    except (subprocess.CalledProcessError, OSError):
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        return False


def ensure_cover(src, dest):
    """Embed a cover only when the destination ALAC does not already have one."""
    global COVER_OK, COVER_SKIP, COVER_NONE, COVER_FAIL
    if has_video_stream(dest):
        log("COVER_SKIP already has video/attached pic: %s" % dest)
        COVER_SKIP += 1
        return

    kind, cover = find_cover(src)
    if kind == "none" or cover is None:
        log("COVER_NONE no art for %s (convert ok; missing art non-fatal)" % dest)
        COVER_NONE += 1
        return

    log("COVER_EMBED kind=%s cover=%s dest=%s" % (kind, cover, dest))
    if embed_cover(dest, cover):
        COVER_OK += 1
        log("COVER_OK kind=%s dest=%s" % (kind, dest))
    else:
        log("COVER_FAIL kind=%s dest=%s (convert kept; embed non-fatal)" % (kind, dest))
        COVER_FAIL += 1


def process_source(raw):
    global CONVERT_OK, CONVERT_SKIP, CONVERT_FAIL, OUTSIDE_MASTER
    global COVER_OK, COVER_SKIP, COVER_NONE, COVER_FAIL
    raw = Path(raw)
    if not raw.is_file():
        log("SKIP_MISSING %s" % raw)
        return

    src = prefer_source(raw)
    if is_lossy(src):
        log("SKIP_LOSSY %s" % src)
        CONVERT_SKIP += 1
        return
    if not is_lossless(src):
        log("SKIP_NOT_LOSSLESS %s" % src)
        CONVERT_SKIP += 1
        return

    dest = dest_for_source(src, CFG.master_root, CFG.alac_root)
    if dest is None:
        log("SKIP_OUTSIDE_MASTER %s master=%s" % (src, CFG.master_root))
        CONVERT_SKIP += 1
        OUTSIDE_MASTER += 1
        return
    if not assert_dest_safe(dest):
        CONVERT_FAIL += 1
        return

    if needs_convert(src, dest):
        log("CONV %s -> %s" % (src, dest))
        if convert_one(src, dest):
            CONVERT_OK += 1
            log("CONV_OK %s" % dest)
        else:
            CONVERT_FAIL += 1
            log("CONV_FAIL %s" % src)
            return
    else:
        CONVERT_SKIP += 1
        log("SKIP_UPTODATE %s" % dest)

    ensure_cover(src, dest)


def process_path_arg(path):
    path = Path(path)
    if path.is_dir():
        chosen = collect_sources(path)
        for src in sorted(chosen.values(), key=lambda p: str(p)):
            process_source(src)
    else:
        process_source(path)


def missing_tools():
    missing = []
    for bin_name in (env_first("FFMPEG") or "ffmpeg", env_first("FFPROBE") or "ffprobe"):
        if shutil.which(bin_name) is None and not Path(bin_name).is_file():
            missing.append(bin_name)
    return missing


def require_tools():
    missing = missing_tools()
    if missing:
        die("ffmpeg/ffprobe not found (%s)" % ", ".join(missing))


def init_config(master_root, alac_root, quiet, release_mbid):
    global CFG
    master = Path(master_root)
    alac = Path(alac_root)
    try:
        master_r = master.resolve()
        alac_r = alac.resolve()
    except OSError:
        master_r, alac_r = master, alac
    if master_r == alac_r:
        # Log file may not exist yet; print before CFG is set.
        print("ERROR ALAC_ROOT must not equal MASTER_ROOT (got %s)" % alac, file=sys.stderr)
        sys.exit(1)
    log_file = env_first("LOG_FILE") or str(alac / "_m_to_alac.log")
    work = Path(tempfile.mkdtemp(prefix="m-to-alac."))
    caa_env = env_first("COVER_ART_ARCHIVE")
    caa_on = caa_env != "0"
    CFG = Config(
        master_root=master,
        alac_root=alac,
        log_file=log_file,
        ffmpeg=env_first("FFMPEG") or "ffmpeg",
        ffprobe=env_first("FFPROBE") or "ffprobe",
        curl_bin=env_first("CURL_BIN"),
        cover_art_archive=caa_on,
        release_mbid=release_mbid or "",
        work_dir=work,
        quiet=quiet,
        caa_url=env_first("CAA_RELEASE_URL") or DEFAULT_CAA_URL,
    )
    CFG.alac_root.mkdir(parents=True, exist_ok=True)
    return work


def cleanup_work(work):
    if work and Path(work).is_dir():
        shutil.rmtree(work, ignore_errors=True)


def build_parser():
    p = argparse.ArgumentParser(
        prog="m_to_alac.py",
        description="Lossless to parallel ALAC tree + cover embed (bulk overlay or Lidarr).",
    )
    p.add_argument(
        "--scan",
        action="store_true",
        help="Walk MASTER_ROOT (default when no files and no Lidarr event)",
    )
    p.add_argument("--print-cover", metavar="FILE", help="Print kind<TAB>path for FILE and exit")
    p.add_argument("--master-root", help="Source/master root (env MASTER_ROOT)")
    p.add_argument("--alac-root", help="ALAC dest root (env ALAC_ROOT)")
    p.add_argument("--event", help="Lidarr event type (or env lidarr_eventtype)")
    p.add_argument(
        "--added-tracks",
        help="Pipe-separated paths (or env lidarr_addedtrackpaths)",
    )
    p.add_argument(
        "--release-mbid",
        help="MusicBrainz Release ID (or env lidarr_albumrelease_mbid)",
    )
    p.add_argument(
        "paths",
        nargs="*",
        help="Files/dirs to convert, or SRC_ROOT DST_ROOT for bulk overlay",
    )
    return p


def looks_like_audio(path):
    return is_lossy(path) or is_lossless(path)




# ===========================================================================
# BEGIN m2a_patch_20261029  (lossy mirror copy + retag/rename handling)
# ---------------------------------------------------------------------------
# Added so that /music_alac is a complete Apple Music import source:
#   * lossy files (mp3/aac/ogg/opus/wma) are COPIED verbatim to the mirror at
#     the same relative path. Never transcoded.
#   * FLAC / lossless keep the existing ffmpeg -> ALAC path, unchanged.
#   * TrackRetag / Rename are no longer discarded: the affected files come
#     from the Lidarr payload, with a bounded per-artist/album fallback.
# Everything here is self-contained: it re-derives MASTER_ROOT / ALAC_ROOT
# from the environment and never relies on main()'s local variables.
# ===========================================================================
M2A_LOSSY_EXT = frozenset((".mp3", ".aac", ".ogg", ".opus", ".wma"))

# Never mirror these, whatever the host's SKIP_DIR_NAMES says. Synology keeps
# deleted files under /music/#recycle; mirroring it would invent fake artists.
M2A_NEVER_MIRROR = frozenset(("#recycle", "$recycle.bin", "recycler",
                              "@eadir", ".trashes", ".trash",
                              "system volume information"))


def m2a_in_never_mirror(path, root):
    """True when any directory component under root is a never-mirror dir."""
    try:
        rel = Path(path).relative_to(Path(root))
    except ValueError:
        return False
    parts = [p.lower() for p in rel.parts[:-1]]
    return any(p in M2A_NEVER_MIRROR or p.startswith(".") for p in parts)


def m2a_lossless_ext():
    """Lossless source extensions, tolerant of the host script's own set."""
    try:
        return {".flac"} | set(OTHER_LOSSLESS)          # noqa: F821
    except Exception:
        return {".flac", ".dsf", ".dff", ".tak", ".ape", ".wav",
                ".wv", ".aiff", ".aif", ".w64", ".tta"}


def m2a_log_path(alac_root):
    """Resolve the log path: host's log_file when set, else <alac>/_m_to_alac.log."""
    try:
        lf = log_file                                      # noqa: F821
    except Exception:
        lf = None
    if lf:
        return lf
    try:
        return str(Path(alac_root) / "_m_to_alac.log")
    except Exception:
        return "/music_alac/_m_to_alac.log"


def m2a_log(msg, log_path=None):
    """Log through the host logger when available, else append/print."""
    if log_path is None:
        log_path = m2a_log_path("/music_alac")
    for args in ((msg, log_path), (msg,)):
        try:
            log(*args)                                    # noqa: F821
            return
        except TypeError:
            continue
        except Exception:
            break
    print(msg, flush=True)
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except OSError:
        pass


def m2a_copy_one(src, dst, log_path=None):
    """Copy one lossy file verbatim into the mirror. Atomic and idempotent.

    Returns OK | SAME | CONFLICT | FAIL <detail>.
    A file is never overwritten when the mirror copy is newer than the source.
    """
    src, dst = Path(src), Path(dst)
    try:
        sst = src.stat()
    except OSError as e:
        return "FAIL stat %s" % e
    if dst.exists():
        try:
            dstt = dst.stat()
            if dstt.st_size == sst.st_size:
                return "SAME"
            if dstt.st_mtime > sst.st_mtime:
                m2a_log("COPY_CONFLICT dst newer than src, left alone: %s"
                        % dst, log_path)
                return "CONFLICT"
        except OSError:
            pass
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".m2a_partial")
    try:
        if tmp.exists():
            tmp.unlink()
        with open(src, "rb") as fsrc, open(tmp, "wb") as fdst:
            shutil.copyfileobj(fsrc, fdst, 1024 * 1024)   # noqa: F821
        shutil.copystat(src, tmp)                          # noqa: F821
        tmp.replace(dst)                  # atomic: mirror never sees a partial
    except Exception as e:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        return "FAIL %s" % e
    for side in (".lrc", ".cue"):
        sc = src.with_suffix(side)
        if sc.is_file():
            try:
                sd = dst.with_suffix(side)
                if not sd.exists() or sd.stat().st_size != sc.stat().st_size:
                    stmp = sd.with_name(sd.name + ".m2a_partial")
                    shutil.copy2(sc, stmp)                 # noqa: F821
                    stmp.replace(sd)
            except OSError:
                pass
    return "OK"


def m2a_iter_files(root):
    """Media files under root that the mirror cares about."""
    lossless = m2a_lossless_ext()
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [d for d in dirnames if not should_skip_dir(d)]  # noqa: F821
        dirnames[:] = [d for d in dirnames if d.lower() not in M2A_NEVER_MIRROR]
        for fn in filenames:
            if fn.startswith("."):
                continue
            if os.path.splitext(fn)[1].lower() in M2A_LOSSY_EXT | lossless:
                yield Path(dirpath) / fn


def m2a_dst_for(src, master_root, alac_root):
    """Mirror path: lossy keeps its name, lossless becomes <stem>.m4a."""
    src = Path(src)
    try:
        rel = src.relative_to(Path(master_root))
    except ValueError:
        return None
    if src.suffix.lower() in M2A_LOSSY_EXT:
        return Path(alac_root) / rel
    return Path(alac_root) / rel.parent / (src.stem + ".m4a")


def m2a_convert_one(src, dst, log_path):
    """Call the host's convert_one, tolerating its real 2-arg signature.

    Deployed host: convert_one(src, dest) -> True/False (no log arg).
    Older/variant hosts took a third log argument. Normalised to OK | FAIL.
    """
    try:
        nargs = convert_one.__code__.co_argcount                # noqa: F821
    except Exception:
        nargs = 3
    if nargs >= 3:
        res = convert_one(src, dst, log_path)                   # noqa: F821
    else:
        res = convert_one(src, dst)                             # noqa: F821
    if res is True or res == "OK":
        return "OK"
    if res is False or res is None:
        return "FAIL"
    return str(res)


def m2a_add_cover(src, dst, master_root, alac_root, log_path, counters):
    """Share the normal cover step, including when --m2a-scan has no CFG."""
    global CFG
    cover_keys = ("cover_ok", "cover_skip", "cover_none", "cover_fail")
    previous = CFG
    temporary = None
    try:
        if CFG is None:
            temporary = tempfile.mkdtemp(prefix="m-to-alac-cover.")
            CFG = Config(
                master_root=master_root,
                alac_root=alac_root,
                log_file=log_path,
                ffmpeg=ffmpeg_bin(),
                ffprobe=ffprobe_bin(),
                curl_bin=env_first("CURL_BIN"),
                cover_art_archive=env_first("COVER_ART_ARCHIVE") != "0",
                release_mbid="",
                work_dir=temporary,
                quiet=False,
                caa_url=env_first("CAA_RELEASE_URL") or DEFAULT_CAA_URL,
            )
        before = (COVER_OK, COVER_SKIP, COVER_NONE, COVER_FAIL)
        safe_master = not under_root(dst, master_root) and _resolved(dst) != _resolved(src)
        if not safe_master or not under_root(dst, alac_root):
            m2a_log("COVER_FAIL refused unsafe destination: %s" % dst, log_path)
            counters["cover_fail"] = counters.get("cover_fail", 0) + 1
            return
        try:
            ensure_cover(src, dst)
        except OSError as exc:
            m2a_log("COVER_FAIL detail=%s dest=%s (convert kept; embed non-fatal)" % (exc, dst), log_path)
            counters["cover_fail"] = counters.get("cover_fail", 0) + 1
        after = (COVER_OK, COVER_SKIP, COVER_NONE, COVER_FAIL)
        for key, b, a in zip(cover_keys, before, after):
            if a != b:
                counters[key] = counters.get(key, 0) + (a - b)
    finally:
        if temporary is not None:
            CFG = previous
            cleanup_work(temporary)


def m2a_process(files, master_root, alac_root, log_path, counters, dry_run=False):
    """Copy lossy / convert lossless for an explicit file list."""
    lossless = m2a_lossless_ext()

    def add_cover(src, dst):
        m2a_add_cover(src, dst, master_root, alac_root, log_path, counters)

    for src in files:
        src = Path(src)
        if not src.is_file():
            m2a_log("SKIP_MISSING %s" % src, log_path)
            counters["skip"] += 1
            continue
        if m2a_in_never_mirror(src, master_root):
            m2a_log("SKIP_RECYCLE %s" % src, log_path)
            counters["skip"] += 1
            continue
        dst = m2a_dst_for(src, master_root, alac_root)
        if dst is None:
            m2a_log("OUTSIDE %s" % src, log_path)
            counters["outside"] += 1
            continue
        ext = src.suffix.lower()
        if ext in M2A_LOSSY_EXT:
            res = "DRY" if dry_run else m2a_copy_one(src, dst, log_path)
            if res == "OK":
                m2a_log("COPY_LOSSY %s -> %s" % (src, dst), log_path)
                counters["ok"] += 1
            elif res == "DRY":
                m2a_log("COPY_LOSSY_DRY %s -> %s" % (src, dst), log_path)
                counters["ok"] += 1
            elif res == "SAME":
                m2a_log("SKIP_EXISTS %s" % dst, log_path)
                counters["skip"] += 1
            elif res == "CONFLICT":
                counters["skip"] += 1
            else:
                m2a_log("COPY_FAIL %s (%s)" % (src, res), log_path)
                counters["fail"] += 1
            continue
        if ext in lossless:
            if not needs_convert(src, dst):                # noqa: F821
                m2a_log("SKIP_EXISTS %s" % dst, log_path)
                counters["skip"] += 1
                if not dry_run:
                    add_cover(src, dst)
                elif not has_video_stream(dst):
                    m2a_log("COVER_DRY missing cover: %s" % dst, log_path)
                continue
            if dry_run:
                m2a_log("CONV_DRY %s -> %s" % (src, dst), log_path)
                counters["ok"] += 1
                continue
            result = m2a_convert_one(src, dst, log_path)
            if result == "OK":
                m2a_log("CONV_OK %s -> %s" % (src, dst), log_path)
                counters["ok"] += 1
                add_cover(src, dst)
            else:
                m2a_log("CONV_FAIL %s (%s)" % (src, result), log_path)
                counters["fail"] += 1
            continue
        m2a_log("SKIP_UNSUPPORTED %s" % src, log_path)
        counters["skip"] += 1
    return counters


def m2a_files_from_payload(master_root, alac_root, log_path=None):
    """Resolve affected files for a retag/rename event. Returns (files, how)."""
    for key in ("lidarr_addedtrackpaths", "lidarr_renamedtrackpaths",
                "lidarr_retaggedtrackpaths"):
        raw = env_first(key)                               # noqa: F821
        if not raw:
            continue
        files = []
        for part in [p for p in raw.replace("\n", "|").split("|") if p.strip()]:
            cand = Path(part.strip())
            if cand.suffix.lower() in M2A_LOSSY_EXT | m2a_lossless_ext():
                files.append(cand)
        if files:
            m2a_log("PAYLOAD files=%d source=%s" % (len(files), key), log_path)
            return files, "payload:%s" % key
        m2a_log("PAYLOAD_USELESS %s (no audio paths)" % key, log_path)

    scope = None
    for key in ("lidarr_artistpath", "lidarr_albumpath", "lidarr_trackfile_path"):
        val = env_first(key)                               # noqa: F821
        if val:
            p = Path(val)
            scope = p if p.is_dir() else p.parent
            m2a_log("PAYLOAD_SCOPE %s=%s" % (key, scope), log_path)
            break
    if scope is not None and Path(scope).is_dir():
        try:
            Path(scope).resolve().relative_to(Path(master_root).resolve())
        except ValueError:
            m2a_log("SCOPE_OUTSIDE %s" % scope, log_path)
            return [], "no_scope"
        files = list(m2a_iter_files(scope))
        m2a_log("FALLBACK_SCOPE dir=%s files=%d" % (scope, len(files)), log_path)
        return files, "fallback_scope:%s" % scope

    m2a_log("NO_SCOPE no payload paths and no artist/album scope; "
            "use --scan for a full backfill", log_path)
    return [], "no_scope"


def m2a_start_already_logged(lp, event):
    """True when the host dispatcher already wrote START for this event.

    Read the last few non-empty log lines and look for a START line naming the
    same event. This keeps the log format to a single START per run without
    depending on where in main() the host writes it.
    """
    try:
        with open(lp, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 4096))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return False
    lines = [ln for ln in tail.splitlines() if ln.strip()][-5:]
    for ln in reversed(lines):
        if "START " in ln:
            return ("event=%s" % event) in ln
        if "DONE " in ln:
            return False
    return False


def m2a_process_event_retag_rename(event, start_logged=None):
    """Entry point for TrackRetag / Rename.

    Emits the affected-file analysis, the per-file work lines and a DONE line
    in the host's existing format. START is written only when the dispatcher
    has not already written it for this event.
    """
    master_root = Path(env_first("MASTER_ROOT", "master_root") or "/music")
    alac_root = Path(env_first("ALAC_ROOT", "alac_root") or "/music_alac")
    lp = m2a_log_path(alac_root)
    if start_logged is None:
        start_logged = m2a_start_already_logged(lp, event)
    if not start_logged:
        m2a_log("START version=1.0.0 master=%s alac=%s event=%s"
                % (master_root, alac_root, event), lp)
    counters = {"ok": 0, "skip": 0, "fail": 0, "outside": 0,
                "cover_ok": 0, "cover_skip": 0, "cover_none": 0,
                "cover_fail": 0}
    files, how = m2a_files_from_payload(master_root, alac_root, lp)
    m2a_log("EVENT_PATH %s -> %s (%d files)" % (event, how, len(files)), lp)
    try:
        dry = str(env_first("M2A_DRY_RUN") or "").strip() in ("1", "true", "yes")
    except Exception:
        dry = False
    m2a_process(files, master_root, alac_root, lp, counters, dry_run=dry)
    m2a_log("DONE ok=%(ok)d skip=%(skip)d fail=%(fail)d outside=%(outside)d "
            "cover_ok=%(cover_ok)d cover_skip=%(cover_skip)d "
            "cover_none=%(cover_none)d cover_fail=%(cover_fail)d" % counters, lp)
    return 1 if counters["fail"] else 0
def m2a_scan_cli(master_root=None, alac_root=None):
    """Full backfill: convert every lossless AND copy every lossy into the mirror.

    Reached via --m2a-scan, so it never depends on what the host's own --scan
    does (that one is left exactly as it was).
    """
    master_root = Path(master_root or env_first("MASTER_ROOT", "master_root") or "/music")
    alac_root = Path(alac_root or env_first("ALAC_ROOT", "alac_root") or "/music_alac")
    lp = m2a_log_path(alac_root)
    if not m2a_start_already_logged(lp, "Scan"):
        m2a_log("START version=1.0.0 master=%s alac=%s event=Scan"
                % (master_root, alac_root), lp)
    counters = {"ok": 0, "skip": 0, "fail": 0, "outside": 0,
                "cover_ok": 0, "cover_skip": 0, "cover_none": 0,
                "cover_fail": 0}
    files = list(m2a_iter_files(master_root))
    m2a_log("SCAN files=%d master=%s" % (len(files), master_root), lp)
    try:
        dry = str(env_first("M2A_DRY_RUN") or "").strip() in ("1", "true", "yes")
    except Exception:
        dry = False
    if dry:
        m2a_log("SCAN_DRY_RUN on", lp)
    m2a_process(files, master_root, alac_root, lp, counters, dry_run=dry)
    m2a_log("DONE ok=%(ok)d skip=%(skip)d fail=%(fail)d outside=%(outside)d "
            "cover_ok=%(cover_ok)d cover_skip=%(cover_skip)d "
            "cover_none=%(cover_none)d cover_fail=%(cover_fail)d" % counters, lp)
    return 1 if counters["fail"] else 0


# ===========================================================================
# END m2a_patch_20261029
# ===========================================================================


def main(argv=None):
    # patched 2026-10-29: full backfill that also copies lossy files
    if "--m2a-scan" in sys.argv:
        return m2a_scan_cli()
    global CONVERT_OK, CONVERT_SKIP, CONVERT_FAIL, OUTSIDE_MASTER
    global COVER_OK, COVER_SKIP, COVER_NONE, COVER_FAIL
    CONVERT_OK = CONVERT_SKIP = CONVERT_FAIL = OUTSIDE_MASTER = 0
    COVER_OK = COVER_SKIP = COVER_NONE = COVER_FAIL = 0

    args = build_parser().parse_args(argv)
    event = lidarr_event(args.event)

    if event == "Test":
        # stdout only. Lidarr records stderr as Error.
        missing = missing_tools()
        if missing:
            print("m_to_alac: Test FAIL missing %s" % ", ".join(missing))
            return 1
        print("m_to_alac: Test OK")
        return 0

    require_tools()

    master = args.master_root or env_first("MASTER_ROOT") or str(default_master_root())
    alac = args.alac_root or env_first("ALAC_ROOT") or str(default_alac_root())
    paths = list(args.paths)
    do_scan = bool(args.scan)

    if (
        not do_scan
        and not args.print_cover
        and not event
        and len(paths) == 2
        and not looks_like_audio(paths[0])
        and not looks_like_audio(paths[1])
    ):
        master, alac = paths[0], paths[1]
        paths = []
        do_scan = True

    quiet = event == "AlbumDownload"
    work = None
    try:
        work = init_config(master, alac, quiet, args.release_mbid)
        log(
            "START version=%s master=%s alac=%s event=%s"
            % (VERSION, CFG.master_root, CFG.alac_root, event or "cli")
        )

        if args.print_cover:
            kind, path = find_cover(args.print_cover)
            line = "%s\t%s" % (kind, path if path is not None else "")
            print(line)
            log("PRINT_COVER %s -> %s" % (args.print_cover, line))
            return 0

        if event == "AlbumDownload":
            added = args.added_tracks or env_first(
                "lidarr_addedtrackpaths", "Lidarr_AddedTrackPaths"
            )
            if not added:
                log("AlbumDownload with empty lidarr_addedtrackpaths; nothing to do")
                return 0
            for p in parse_added_track_paths(added):
                process_source(p)
        elif do_scan or (not paths and not event):
            if not CFG.master_root.is_dir():
                die("MASTER_ROOT not a directory: %s" % CFG.master_root)
            chosen = collect_sources(CFG.master_root)
            for src in sorted(chosen.values(), key=lambda p: str(p)):
                process_source(src)
        elif paths:
            for a in paths:
                process_path_arg(a)
        elif event in ("TrackRetag", "Rename"):
            # patched 2026-10-29: process only the affected files
            return m2a_process_event_retag_rename(event)
        elif event:
            log("IGNORE event=%s (only AlbumDownload / Test / CLI)" % event)
            return 0
        else:
            build_parser().print_usage(sys.stderr)
            return 2

        log(
            "DONE ok=%s skip=%s fail=%s outside=%s cover_ok=%s cover_skip=%s cover_none=%s cover_fail=%s"
            % (
                CONVERT_OK,
                CONVERT_SKIP,
                CONVERT_FAIL,
                OUTSIDE_MASTER,
                COVER_OK,
                COVER_SKIP,
                COVER_NONE,
                COVER_FAIL,
            )
        )
        if event == "AlbumDownload" and CONVERT_OK == 0 and CONVERT_FAIL == 0 and OUTSIDE_MASTER > 0:
            err = (
                "ERROR no tracks under MASTER_ROOT "
                "(set MASTER_ROOT / --master-root to Lidarr library root)"
            )
            log(err)
            print(err, file=sys.stderr, flush=True)
            return 1
        if CONVERT_FAIL:
            return 1
        return 0
    finally:
        cleanup_work(work)


if __name__ == "__main__":
    sys.exit(main())
