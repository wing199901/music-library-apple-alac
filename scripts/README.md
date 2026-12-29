# m_to_alac.py — one CLI for bulk overlay and Lidarr

Single ASCII-safe Python entrypoint. Converts lossless masters into a **parallel ALAC tree** (same relative path) and embeds album art using a fixed priority. Masters stay put: the script never writes `.m4a` into `MASTER_ROOT` and never deletes sources.

Windows uses **`py`**. There is no `.ps1` wrapper and no second “ascii” Python file.

Apple Music ingest stays **manual / semi-auto**: after new ALAC files appear, use File → **Add Folder to Library…** on the ALAC root (or Delete-from-Library + re-Add for cover/tag refreshes). This script does not talk to Apple Music.

Not a fork of TheCaptain989/lidarr-flac2mp3.

## Run it

```text
# Windows bulk overlay (defaults MASTER_ROOT=M:\  ALAC_ROOT=D:\Music-ALAC)
py scripts\m_to_alac.py
py scripts\m_to_alac.py M:\ D:\Music-ALAC

# Linux/Docker bulk overlay (defaults /music → /music-alac)
python3 scripts/m_to_alac.py
python3 scripts/m_to_alac.py --scan

# Full backfill: convert lossless AND copy lossy verbatim.
# Reads MASTER_ROOT / ALAC_ROOT from the environment (CLI --master-root / --alac-root are not used).
# If ALAC_ROOT is unset, this path defaults to /music_alac (not /music-alac).
python3 scripts/m_to_alac.py --m2a-scan

# One album / files (still mapped under MASTER_ROOT)
py scripts\m_to_alac.py M:\Artist\Album\track.flac
```

Need `ffmpeg` and `ffprobe` on PATH (`FFMPEG` / `FFPROBE` override).

## Lidarr Custom Script Path

**Settings → Connect → + → Custom Script**

Lidarr’s **Path** field must be an existing file (it does not accept `py script.py` as one string). Use Path + Arguments:

| | Windows | Docker / Linux |
| --- | --- | --- |
| **Path** | `C:\path\to\scripts\m_to_alac.py` (associated with `py`) **or** `C:\Windows\py.exe` | `/scripts/m_to_alac.py` (shebang) **or** `/usr/bin/python3` |
| **Arguments** | if Path is `py.exe`: `C:\path\to\scripts\m_to_alac.py` plus optional `--master-root M:\ --alac-root D:\Music-ALAC` | if Path is `python3`: `/scripts/m_to_alac.py` plus optional `--master-root /music --alac-root /music-alac` |

Same commands outside Lidarr:

```text
# Windows
py C:\path\to\scripts\m_to_alac.py
python C:\path\to\scripts\m_to_alac.py

# Docker
python3 /scripts/m_to_alac.py
```

| | |
| --- | --- |
| Name | `m_to_alac` |
| On | **On Release Import**, **On Upgrade**, **On Rename**, and **On Track Retag** |
| Test | must exit 0 (`m_to_alac: Test OK` on stdout; fails if ffmpeg/ffprobe missing) |

Mount this repo’s `scripts/` at `/scripts` in Docker, and both music trees. `MASTER_ROOT` must be Lidarr’s library root (the prefix of `lidarr_addedtrackpaths`).

On Import/Upgrade Lidarr sets `lidarr_eventtype=AlbumDownload` and `lidarr_addedtrackpaths` (pipe-separated). MusicBrainz **Release** ID is `lidarr_albumrelease_mbid` (not `lidarr_album_mbid`, which is the release group).

On Rename / On Track Retag Lidarr sets `lidarr_eventtype=Rename` or `TrackRetag`. Affected files come from `lidarr_addedtrackpaths`, `lidarr_renamedtrackpaths`, or `lidarr_retaggedtrackpaths`. If those are empty, the script falls back to `lidarr_artistpath` / `lidarr_albumpath` / `lidarr_trackfile_path` (that directory, and only if it sits under `MASTER_ROOT`). Other Lidarr events are ignored.

If `ALAC_ROOT` is unset, TrackRetag / Rename default the mirror to `/music_alac`. Those events read `MASTER_ROOT` / `ALAC_ROOT` from the environment. Set both on the Lidarr process so they write the same tree as AlbumDownload.

Equivalent CLI flags: `--event AlbumDownload --added-tracks "a.flac|b.flac" --release-mbid <uuid>`. `--event TrackRetag` and `--event Rename` use the Lidarr env payload above.

Lidarr Connect has no env-var editor; pass `--master-root` / `--alac-root` in **Arguments**, or set `MASTER_ROOT` / `ALAC_ROOT` / `LOG_FILE` / `COVER_ART_ARCHIVE` on the Lidarr process/container.

## Environment

| Env | Linux/Docker default | Windows default |
| --- | --- | --- |
| `MASTER_ROOT` | `/music` | `M:\` |
| `ALAC_ROOT` | `/music-alac` (`--scan` / AlbumDownload / CLI). `--m2a-scan`, TrackRetag, and Rename default to `/music_alac` when unset | `D:\Music-ALAC` |
| `LOG_FILE` | `$ALAC_ROOT/_m_to_alac.log` | `%ALAC_ROOT%\_m_to_alac.log` |
| `COVER_ART_ARCHIVE` | `1` (set `0` to disable network art) | same |

Optional: `FFMPEG`, `FFPROBE`, `CURL_BIN` (Cover Art Archive; otherwise Python `urllib`), `CAA_RELEASE_URL`.

Never point `ALAC_ROOT` at the FLAC/master tree.

## Convert behavior

- Prefer `.flac`; other lossless (`.wav`, `.dsf`, `.ape`, …) only if needed
- Never lossy → ALAC
- `--scan` / AlbumDownload / CLI file args skip lossy sources
- `--m2a-scan`, TrackRetag, and Rename copy `.mp3` / `.aac` / `.ogg` / `.opus` / `.wma` verbatim to the same relative path (never transcoded). Sidecar `.lrc` / `.cue` are copied when present. A newer mirror copy is left alone.
- `ffmpeg -c:a alac -f mp4` → `*.partial.m4a` on the **same volume** as the destination, then replace `*.m4a`
- Overlay: skip encode when the `.m4a` exists and is not older than the source
- After convert, and after an overlay skip, embed a cover if the `.m4a` has none. Files that already have a cover are not rewritten.
- Convert failure → exit 1; missing art → log `COVER_NONE` and still exit 0
- `M2A_DRY_RUN=1` (also `true` / `yes`) logs `--m2a-scan` / TrackRetag / Rename actions without writing

## Cover embed priority

1. Embedded picture from the source lossless file (FLAC/etc.)
2. Same album folder: `cover.jpg` / `Cover.jpg`
3. Same album folder: `folder.jpg` / `Folder.jpg`
4. Other Lidarr-downloaded art already in the album folder; **prefer the larger image** (pixel area, then file size). Name list (case-insensitive):

   `cover.png` `cover.jpeg` `cover.webp` `cover.bmp`  
   `folder.png` `folder.jpeg` `folder.webp` `folder.bmp`  
   `poster.jpg` `poster.jpeg` `poster.png` `poster.webp`  
   `fanart.jpg` `fanart.jpeg` `fanart.png` `fanart.webp`  
   `banner.jpg` `banner.jpeg` `banner.png` `banner.webp`  
   `disc.jpg` `disc.jpeg` `disc.png` `disc.webp`  
   `front.jpg` `front.jpeg` `front.png` `front.webp`  
   `back.jpg` `back.jpeg` `back.png` `back.webp`  
   `album.jpg` `album.jpeg` `album.png` `album.webp`  
   `albumart.jpg` `albumart.jpeg` `albumart.png` `albumartsmall.jpg`  
   `artwork.jpg` `artwork.jpeg` `artwork.png` `artwork.webp`  
   `scan.jpg` `scan.jpeg` `scan.png`  
   `logo.jpg` `logo.jpeg` `logo.png` `clearlogo.png` `clearlogo.jpg`  
   plus `cover.jpg` / `folder.jpg` as a case-insensitive fallback (e.g. `COVER.JPG`) if steps 2–3 missed them

5. Only if a MusicBrainz **Release** ID is available (Lidarr `lidarr_albumrelease_mbid`, or tags such as `MUSICBRAINZ_ALBUMID`): fetch `https://coverartarchive.org/release/<mbid>/front`. Never scrape random web images. Never use the release-group ID as a CAA `/release/` lookup.
6. If still none: skip embed, log `COVER_NONE`, treat as non-fatal.

Skip embed when the `.m4a` already has a video / attached-pic stream. Embed uses audio `-c:a copy` + `mjpeg` `attached_pic`. Overlay skip still runs this check, so a skipped ALAC with no cover gets one. TrackRetag, Rename, and `--m2a-scan` use the same cover step after convert or skip.

## Tests (no copyrighted music)

Synthetic sine/color fixtures via ffmpeg:

```bash
python3 scripts/test_m_to_alac.py          # path/cover rules; no ffmpeg
bash scripts/test-m-to-alac.sh             # convert + cover; needs ffmpeg
```

## Apple Music

New or changed `.m4a` files are not picked up by Sync Library until you **Add Folder** (or re-Add after Delete from Library, keeping files on disk). See [RUNBOOK.md](../RUNBOOK.md).
