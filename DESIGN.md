
# DESIGN — Windows Media Disk Migration

Migrate family photos and videos from old Windows hard disks to a new external
exFAT harddisk via a Linux machine: hash-verified, duplicate-free, organized by
EXIF date, fully indexed in SQLite.

**Status:** implemented and tested (Python side: end-to-end on synthetic data;
C# side: reviewed for C# 5 / in-box `csc.exe` compatibility, not
compile-tested, see T1).

## 1. Scope

In scope: camera/phone captures (JPEG, HEIC, camera RAW, TIFF scans; MOV, AVI,
MP4, AVCHD, DV-family video), dedup by content hash, EXIF-date organization,
integrity verification, provenance tracking, crash resumability on both sides.

Out of scope (deliberate): screenshots and downloads (PNG, BMP, GIF, WebP, PSD;
MKV, WebM, FLV, VOB), backup of system files, writing anything to source disks
(all source access is read-only).

## 2. Architecture

Indexing happens on Windows because the fragile part, reading old NTFS disks,
belongs to the OS that wrote them. Linux receives a complete manifest and pulls
only the files worth keeping.

```mermaid
flowchart TD
  subgraph WIN["Windows PC (per disk)"]
    W1["diskindexer.exe<br/>phase 1: enumerate<br/>(metadata only)"] --> W2["phase 2: hash only<br/>size-collision groups"]
    W2 --> W3["JSONL manifests<br/>one per stage"]
  end
  subgraph LIN["Linux box"]
    L1["diskpuller.py pull<br/>dedup-aware, verified"] --> L2["diskpuller.py finalize<br/>exiftool / ffprobe"]
    L2 --> L3["index.db + duplicates.csv"]
  end
  W3 --> L1
  S1["old NTFS disk<br/>(read-only SMB share)"] -->|bytes, once per unique file| L1
  L1 --> D1["external exFAT disk<br/>one folder per stage"]
  L2 --> D1
```

Key timing property: dedup decisions are complete before any media bytes cross
the network, so duplicate content is never transferred.

## 3. Components

| File | Runs on | Role |
| --- | --- | --- |
| `indexer/diskindexer.cs` | Windows | Enumerate configured stages, hash dedup candidates, write JSONL manifests. Zero install: compiles with the .NET Framework `csc.exe` already on the machine (C# 5 compatible). |
| `puller/diskpuller.py` | Linux | `pull`: verified, resumable, dedup-aware copy from SMB. `finalize`: metadata pass, EXIF-date reorganize, SQLite build. Python 3.8+, standard library only. |
| `mediatypes.cfg` | both | Stage definitions (extensions + handler). Must stay identical on both machines. |
| `RUNBOOK.md` | both | Operational procedure, start to finish. |
| `DESIGN.md` | (this file) | Design rationale and test procedures. |

## 4. Data contracts

**Manifest** (`manifest-<label>-<stage>.jsonl`, UTF-8, one object per line):

```json
{"stage":"photos","path":"Users\\asgeir\\Pictures\\IMG_001.jpg","ext":"jpg",
 "size":3041255,"mtime":"2011-07-15T10:00:00Z","sha256":"e3b0...855","err":null}
```

- `path`: relative to the disk root, backslash separators, JSON-escaped.
- `sha256`: `null` unless the file's size is shared with another file (dedup
  candidate). Zero-byte files get the SHA-256 of empty input
  (`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`)
  without being read.
- `err`: hashing error text, or `null`. A file with `err` is still copied later;
  it just cannot be dedup-checked.
- `<label>`: drive letter + NTFS volume serial (e.g. `D-4A1B2C3D`). Two
  physical disks that both carried letter `D:` can never be confused.

**Resume file** (`resume-<label>.tsv`): `escaped-relpath<TAB>sha256`, appended
after every successful hash. A crash loses at most the line in flight.

**State file** (`copied.jsonl`, Linux): one JSON object per copied file:
`{disk, src, dst, sha256, size, mtime, stage, ext}`. Append-only; a torn last
line after a crash is ignored on reload (the interrupted copy is redone via the
`.part` retry).

**Duplicates report** (`duplicates.csv`): `winner_disk, winner_src, dup_disk,
dup_src, size, sha256`. Cross-disk duplicates (content pulled by an earlier
run) are recorded with winner `(pulled-earlier)`.

**Index** (`index.db`, SQLite, kept off exFAT):

```sql
CREATE TABLE files(
  dst TEXT PRIMARY KEY, stage TEXT, ext TEXT, size INTEGER, sha256 TEXT,
  src TEXT, disk TEXT, mtime TEXT, taken TEXT,
  make TEXT, model TEXT, width INTEGER, height INTEGER,
  duration_s REAL, codec TEXT);
CREATE TABLE duplicates(
  winner_disk TEXT, winner_src TEXT, dup_disk TEXT, dup_src TEXT,
  size INTEGER, sha256 TEXT);
CREATE INDEX idx_files_sha ON files(sha256);
```

## 5. Design decisions and rationale

1. **Index on Windows, pull on Linux.** Each side does what its OS is best at:
   Windows reads its own NTFS natively (its USB stack cannot drive the new
   external disk); Linux writes exFAT and runs the tooling. The manifest is
   the contract between them.
2. **JSONL, not SQLite, on the Windows side.** Append-only line files are
   crash-proof by construction: a torn last line is the only possible damage.
   SQLite on a machine that may bluescan mid-write is the failure we designed
   around. SQLite appears only at the end, built on Linux.
3. **Enumerate with `FindFirstFileEx`** (`FindExInfoBasic`, `LARGE_FETCH`,
   `\\?\` long-path prefix), skipping reparse points (junction/symlink loops,
   OneDrive placeholders) and system directories. Enumeration is metadata-only
   and completes in minutes even on full disks.
4. **Hash only size-collision groups.** Identical content necessarily has
   identical size; contrapositive: a unique file size cannot have a duplicate.
   So every true duplicate lies inside a size-collision group, and hashing only
   candidates provably finds all of them while typically reading 20 to 40
   percent of the bytes. Less mechanical stress on irreplaceable old disks.
5. **Resumable hashing** via the append-only resume file. Re-running a scan
   repeats only enumeration (minutes) and re-hashes only unfinished work.
6. **Dedup before transfer; winner = shortest original path** (tie-break:
   lexicographic). Usually the "original" location beats `Copy of Copy of`.
   Losers are recorded, never transferred. Content already pulled by an
   earlier disk is also skipped (state SHA index).
7. **One network pass per unique file, inline hashing.** The puller streams
   source to destination while computing SHA-256; size is always verified, the
   hash whenever the manifest has one. Writes go to `<dst>.part` and are
   atomically renamed, so a crash never leaves a partial file posing as a copy.
8. **Metadata extraction after the copy, on Linux local disks.** Separation of
   failure profiles: the manifest must be exhaustive (walker never fails on one
   file), metadata is best-effort (a missing EXIF tag is a shrug). exiftool's
   own hash feature (`ImageDataHash`) covers raw image payloads only, not whole
   files or videos, and a corrupt file can hang a format parser, so no parser
   ever sits in the manifest loop. Dedup-first also means metadata is extracted
   only for kept files, typically 20 to 40 percent fewer.
9. **exFAT destination** (Windows/Mac/Linux interop, files over 4 GB). No
   journal: always unmount cleanly. SQLite index and state files live on the
   Linux machine, never on exFAT.
10. **Config-driven stages** (`mediatypes.cfg`): each stage has a handler
    (`exif`, `video`, `none`) and an extension list; first stage claiming an
    extension wins. Defaults target family captures: PNG/screenshots and
    downloaded/ripped video are not indexed. Archives (zip/rar/7z) ship
    commented out for a later analysis pass.
11. **Source integrity**: shares mounted read-only, guest access off,
    credentials in a 600-mode file, SMB3. The puller never writes to the share.
12. **Accepted verification asymmetry.** Unique-size files are verified by size
    only (their Windows-side hash was skipped by design). A full hash pass
    over the destination copies can close this later without touching the old
    disks again (future work).

## 6. Failure modes and handling

| Failure | Handling |
| --- | --- |
| Scan crash mid-hash | Resume file preserves done work; rerun continues |
| Copy crash mid-file | `.part` file remains; rerun re-copies; state gains no entry |
| Torn state/manifest line | Skipped with warning on reload |
| One unreadable/locked file | Recorded in `errors-*.txt` / `pull-errors.jsonl`; scan or pull continues |
| Source changed between index and pull | SHA mismatch caught inline; file skipped, logged |
| Stage missing from Linux config | `WARN: stage '...' not in config`; treated as `none` |
| Duplicate manifest lines / stale manifests | Idempotent by (disk, src) key; safe re-runs |
| Disk physically failing | Stop on repeated read errors; image with `ddrescue` instead (RUNBOOK) |

## 7. Test procedures

Tests T3 to T6 run entirely on Linux with synthetic data and were executed
against the current code. T1, T2 run on the Windows PC (the C# side has not
been compile-tested yet). T7 is the real-world pilot.

### T1 — Indexer compile and run (Windows, required first)

```
C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /out:diskindexer.exe diskindexer.cs
```

**Pass:** compiles with zero errors. If it does not, stop and fix before
anything else; nothing else can be trusted until the indexer compiles.

### T2 — Indexer behavior on a fixture folder (Windows)

Create `C:\T2` with: two identical `a.jpg` copies in different folders,
`screenshot.png`, `film.mov`, `bild æøåå.jpg`, a 0-byte `empty.jpg`, and one
`.jpg` under a deeply nested folder with a total path over 260 characters.

```
diskindexer.exe C:\T2 C:\T2out mydisk
```

**Pass criteria:**
- `manifest-mydisk-photos.jsonl` lists both `a.jpg` copies with identical
  `sha256`; `screenshot.png` absent; `empty.jpg` has SHA
  `e3b0c442...855` and was never read; the long-path file present; the
  `æøå` name intact when the file is opened as UTF-8.
- `manifest-mydisk-clips.jsonl` lists `film.mov` only.
- No `[archives]` manifest.
- Re-run: console reports `Resuming: N previously hashed files will be skipped.`
- `errors-mydisk.txt` empty.

### T3 — Puller on synthetic manifests (Linux)

Build a fake share and manifests (dup pair in photos, dup pair in clips, two
unique archives, a `screenshot.png` in the source that the manifest correctly
does not mention):

```bash
mkdir -p src/photos src/backup src/clips src/downloads src/archives
head -c 100 /dev/zero | tr '\0' 'A' > src/photos/IMG_001.jpg
cp src/photos/IMG_001.jpg src/backup/IMG_001.jpg
head -c 500 /dev/zero | tr '\0' 'B' > src/photos/unique.jpg
head -c 900 /dev/zero | tr '\0' 'S' > src/downloads/screenshot.png
head -c 1000 /dev/zero | tr '\0' 'C' > src/clips/clip.mov
cp src/clips/clip.mov src/clips/clip_copy.mov
head -c 300 /dev/zero | tr '\0' 'Z' > src/archives/backup.zip
head -c 350 /dev/zero | tr '\0' 'R' > src/archives/stuff.rar
```

Then write `manifest-<label>-{photos,clips,archives}.jsonl` with the real
SHA-256 values (records exactly as in section 4; unique-size files get
`"sha256": null`), and run:

```bash
python3 diskpuller.py pull --manifest 'manifest-*.jsonl' \
  --src-root src --dest archive --state state/copied.jsonl
```

**Pass criteria (observed on current code):**
- `Files to consider: 7. Winners: 5. Duplicate records: 2.`
- `copied 5, skipped 0, failed 0, duplicates recorded 2`
- Destination tree: one copy of each unique file under
  `archive/<stage>/<year>/<year-month>/`; no PNG anywhere.
- `duplicates.csv` has exactly 2 rows; the losers are the expected paths.

### T4 — Pull resume (Linux)

Re-run the T3 command verbatim.

**Pass:** `copied 0, skipped (already present) 5`; `duplicates.csv` unchanged
(no re-appended rows).

### T5 — Finalize (Linux)

```bash
python3 diskpuller.py finalize --dest archive \
  --state state/copied.jsonl --db index.db --cfg mediatypes.cfg
```

**Pass criteria (observed):**
- With exiftool present: photos move into EXIF-date folders; clips without
  ffprobe stay on mtime folders with a warning; archives untouched.
- Final summary: `5 files (archives=2, clips=1, photos=2), 2 duplicate paths`.
- `files` table: 5 rows with correct stages; `duplicates` table: 2 rows.

### T6 — Config toggles (Linux)

- Ship `mediatypes.cfg` as-is (archives commented out): `finalize` reports
  only `photos`/`clips` stages; a record of stage `archives` would warn
  `stage 'archives' not in config`.
- Enable `[archives]`: same run reports `archives` and treats it as `none`.

### T7 — Real-disk pilot

One real disk, full procedure from RUNBOOK.

**Acceptance:**
- Indexer completes without growing `errors-*.txt` (or every error explained).
- Pull ends with `failed 0`, or every entry in `pull-errors.jsonl` understood
  (re-index and retry each; a source-changed file must hash-match on retry).
- Spot check: 10 random files from `index.db` open and display correctly;
  sizes match manifest; every duplicate in `duplicates.csv` verified identical
  to its winner by content.

## 8. Known limitations and future work

- C# side not compile-tested yet (T1 outstanding; no .NET toolchain was
  available in the authoring environment).
- Unique-size files: size-only transfer verification (decision 12).
- Duplicate winners with equal path length are picked lexicographically
  (arbitrary but recorded).
- exiftool runs one batch per stage; on very large libraries a chunked
  invocation would bound memory.
- Possible later: full hash pass over destination copies (canonical registry),
  perceptual dedup (`imagehash`) for near-duplicates, `ddrescue` integration.

## 9. Repository layout

```
media-migration/
├── DESIGN.md          ← this document
├── RUNBOOK.md         ← operational procedure
├── mediatypes.cfg     ← stage configuration (identical on both machines)
├── indexer/
│   └── diskindexer.cs
└── puller/
    └── diskpuller.py
```

Keep `mediatypes.cfg` at the repo root and treat it as the single source of
truth: edit it in the repo, then deploy the same file to both machines.
