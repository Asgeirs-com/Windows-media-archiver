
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
  subgraph WIN["Windows PC"]
    W1["diskindexer.exe<br/>enumerate per disk<br/>(metadata only, no reads)"] --> W3["JSONL manifests<br/>one per stage"]
    W3 --> W2["diskindexer.exe --resolve<br/>GLOBAL dedup, all disks attached:<br/>tier1 size - tier2 128KB fp - tier3 full sha"]
    W2 --> W3
  end
  subgraph LIN["Linux box"]
    L1["diskpuller.py pull<br/>dedup-aware, verified"] --> L2["diskpuller.py finalize<br/>exiftool / ffprobe"]
    L2 --> L3["index.db + duplicates.csv"]
  end
  W3 --> L1
  S1["old NTFS disks<br/>(read-only SMB shares)"] -->|bytes, once per unique file| L1
  L1 --> D1["external exFAT disk<br/>one folder per stage"]
  L2 --> D1
```

Key timing property: dedup decisions are complete before any media bytes cross
the network, so duplicate content is never transferred.

## 3. Components

| File | Runs on | Role |
| --- | --- | --- |
| `indexer/diskindexer.cs` | Windows | Enumerate configured stages, hash dedup candidates, write JSONL manifests. Zero install: compiles with the .NET Framework `csc.exe` already on the machine (C# 5 compatible). |
| `puller/localindex.py` | Linux | Enumerates a locally mounted disk (old NTFS partition) into standard manifests, dedup-aware of the archive via the pull state; full-sha colliders, archive duplicates reported not re-copied. |
| `puller/cloudsync.py` | any OS (Python stdlib) | Prepares deduplicated rclone uploads to Jottacloud: global remote-MD5 skip, cross-source dedup, cached MD5s, extra reference sets (`--md5-file` local, `--md5-remote` cloud registry), live hashing panel; rclone does the verified transfers. Runs on ANY machine with the disk attached - the cloud itself is the dedup reference. |
| `puller/diskpuller.py` | Linux | `pull`: verified, resumable, dedup-aware copy from SMB. `finalize`: metadata pass, EXIF-date reorganize, SQLite build. Python 3.8+, standard library only. |
| `mediatypes.cfg` | both | Stage definitions (extensions + handler). Must stay identical on both machines. |
| `RUNBOOK.md` | both | Operational procedure, start to finish. |
| `DESIGN.md` | (this file) | Design rationale and test procedures. |

## 4. Data contracts

**Manifest** (`manifest-<label>-<stage>.jsonl`, UTF-8, one object per line):

```json
{"stage":"photos","path":"Users\\asgeir\\Pictures\\IMG_001.jpg","ext":"jpg",
 "size":3041255,"mtime":"2011-07-15T10:00:00Z","fp":"p64:9f2a...c1",
 "sha256":null,"err":null}
```

The **first line is a `_meta` header** (consumers skip any record containing
`_meta`):

```json
{"_meta":1,"disk":"D-4A1B2C3D","drive":"D:","root":"D:\\","stage":"photos",
 "scanned":"2026-12-17T00:40:00Z","resolved":"2026-12-17T01:30:00Z"}
```

The puller locates each disk's mounted share by **fingerprint**: sample
records (path + exact size) are probed against `--src-root` and its
subdirectories; the directory where a majority of samples match is that disk.
Share and mount names are irrelevant, CIFS cannot expose a Windows volume
serial, so content identity is used instead.

- `path`: relative to the disk root, backslash separators, JSON-escaped.
- `fp` (fingerprint): `null` for files never opened (unique size across the
  whole inventory); `"sha256:<hex>"` for files fully hashed (all files <= 128 KB
  whose size collides, plus confirmed large duplicates); `"p64:<hex>"` for the
  128 KB partial fingerprint (head 64 KB + tail 64 KB) of larger colliders.
- `sha256`: full content hash, `null` until confirmed. Zero-byte files get the
  SHA-256 of empty input
  (`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`)
  without being read.
- `err`: fingerprint/hash error text, or `null`. A file with `err` is still
  copied later; it just cannot be dedup-checked.
- `<label>`: drive letter + NTFS volume serial (e.g. `D-4A1B2C3D`). Two
  physical disks that both carried letter `D:` can never be confused.

**Resume file** (`resume-<label>.tsv`): `escaped-relpath<TAB>value`, appended
after every successful fingerprint or full hash (`value` = `p64:<hex>`,
`sha256:<hex>`, or a legacy bare hex from pre-fingerprint runs). A crash loses
at most the line in flight.

**State file** (`copied.jsonl`, Linux): one JSON object per copied file:
`{disk, src, dst, sha256, fp, size, mtime, stage, ext}`. The sha256 is ALWAYS
computed during the copy (the bytes are in RAM anyway) and verified against the
manifest when it has one, so the archive ends with a complete verified hash
registry. Append-only; a torn last line after a crash is ignored on reload
(the interrupted copy is redone via the `.part` retry).

**Duplicates report** (`duplicates.csv`):
`winner_disk, winner_src, dup_disk, dup_src, size, sha256, confirmed, same_name`.
`confirmed` is `yes` (full-hash proven) or `fp-only` (partial-fingerprint
evidence, only possible with `--allow-unconfirmed`). `same_name` is a
human-review signal, never a matching criterion: renames are the most common
duplicate pattern, so filenames cannot participate in matching. Cross-disk
duplicates (content pulled by an earlier run) are recorded with winner
`(pulled-earlier)`.

**Provenance export** (`provenance.csv`, written by finalize):
`dst, disk, src, stage, sha256` - one row per archived file, mapping the
archive location back to the original disk and full source path. Winner
provenance lives in `index.db` (`files.src`, `files.disk`) too; the CSV exists
because original FOLDER names often carry family context ("Sommer 2009
Hvaler", "Mors kamera") that no EXIF field contains, and it must stay
retrievable without opening a SQLite shell.

**Index** (`index.db`, SQLite, kept off exFAT):

```sql
CREATE TABLE files(
  dst TEXT PRIMARY KEY, stage TEXT, ext TEXT, size INTEGER, sha256 TEXT, fp TEXT,
  src TEXT, disk TEXT, mtime TEXT, taken TEXT,
  make TEXT, model TEXT, width INTEGER, height INTEGER,
  duration_s REAL, codec TEXT);
CREATE TABLE duplicates(
  winner_disk TEXT, winner_src TEXT, dup_disk TEXT, dup_src TEXT,
  size INTEGER, sha256 TEXT, confirmed TEXT, same_name TEXT);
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
4. **Three-tier dedup on the GLOBAL inventory** (per-disk hashing was the
   original design; it was wrong, and the flaw was caught before any real
   migration): duplicates live ACROSS disks, so a file unique on its own disk
   may still be a duplicate of a file on another. The `--resolve` step loads
   every manifest at once and applies cheapest evidence first:
   - tier 1: size (free, from enumeration; unique across the whole inventory
     => provably no duplicate, file never opened at all)
   - tier 2, stage A: 16 KB head fingerprint of every collider, ONE seek per
     file (files <= 16 KB fully hashed for free). Disks run in PARALLEL, one
     worker thread per disk: each is an independent spindle, so total time is
     bounded by the slowest disk, not the sum of all.
   - tier 2, stage B: 128 KB head+tail fingerprint, only for files whose
     (size + head) still collides. Same-camera JPEGs with templated EXIF
     heads just pay one tail read that separates them; nothing is ever
     falsely collapsed. This two-stage split exists because the real
     inventory (745k files) turned 93% of files into size-colliders: stage A
     at ~1 seek per file is the only way to keep the pass affordable.
   - tier 3: full SHA-256, only for files whose (size + fingerprint) still
     collides: probable duplicates, confirmed with certainty.
   Filename is deliberately excluded from matching (renames are the most
   common duplicate pattern); it is reported in duplicates.csv instead.
5. **Resumable resolve** via the append-only resume file (fingerprints and
   full hashes). Re-running `--resolve` reuses everything and reports per-disk
   pending work; a disk swapped out mid-inventory is detected by a sample
   fingerprint check (paths + sizes), which also guards against reused drive
   letters.
6. **Dedup before transfer; winner = shortest original path** (tie-break:
   lexicographic). Usually the "original" location beats `Copy of Copy of`.
   Losers are recorded, never transferred. Groups form across ALL disks;
   content already pulled by an earlier run is also skipped (state fingerprint
   and SHA indexes). **Strict gate**: the puller refuses probable-but-
   unconfirmed duplicate groups (`--allow-unconfirmed` overrides and marks
   them `fp-only` in the report).
7. **One network pass per unique file, inline hashing.** The puller streams
   source to destination while computing SHA-256; size is always verified, the
   full hash ALWAYS computed (and checked against the manifest when it has
   one), closing the verification asymmetry for every transferred file at
   zero extra I/O. Writes go to `<dst>.part` and are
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
12. **Two duplicate populations, one tool each.** Byte-identical duplicates
    are handled by the migration pipeline with certainty. Near-duplicates
    (same photo, different bytes: re-encoded WhatsApp copies, in-place EXIF
    edits, resaves) cannot be caught by ANY hashing scheme, because their
    bytes differ; an exact byte-copy never changes size, so a "same photo,
    different size" pair is by definition a modified file. Those are handled
    post-migration on the Linux side by a perceptual-hash REPORT (human
    decides, nothing is auto-deleted). Cost note: near-dupes with different
    sizes cost the migration nothing, different sizes never even collide.

13. **Cloud tier: one-way safety net, never the archive** (Dec 23-25).
    rclone with the native jottacloud backend does verified transfers
    (`--checksum`, MD5 is the account-wide currency). cloudsync prepares
    deduplicated upload lists: global remote-MD5 skip, cross-source
    dedup (earlier source wins), a local MD5 cache keyed
    `path+size+mtime` (rerun-safe, Ctrl+C-safe). New content lands in
    `inbox/<disk-label>/`, never mixed with the curated tree. The cloud
    copy protects against site loss; the local exFAT archive remains the
    system of record.
14. **Central MD5 registry** (cloudsync 1.2, Asgeir's design). Reference
    MD5 sets for content the remote listing cannot see (the phone Photos
    mountpoint, the Sync/DCIM area, another machine's sets) are pushed
    to `MediaArchive/.md5-registry/` once; any harvesting machine pulls
    them with `--md5-remote`. A registry is DOWNLOADED and parsed, never
    listed: an `lsf` listing returns the MD5 of the registry text file
    itself, not the hashes inside it. All project list formats parse
    (lsf, audit, md5.cache). Missing registry = warning, not error.
15. **Multi-machine harvesting.** cloudsync and localindex are stdlib
    Python and run wherever the disk is attached; each machine
    authenticates rclone itself (Jotta token-family reuse detection
    breaks copied configs - never share rclone.conf). Because every
    uploaded byte becomes a cloud-listed MD5, the cloud itself is the
    machine-independent dedup reference: any machine can harvest any
    source and push only content that is new to the WHOLE account.
    Local `--md5-file` sets and the cloud registry coexist; skips are
    labeled by origin in the audit CSV.
16. **Dual content keys: SHA-256 for the pipeline, MD5 for the cloud**
    (diskindexer 1.7). SHA-256 remains the identity of record (pull-time
    verification, collider confirmed-split logic, test suites). Stage 3
    now computes BOTH hashes in the same pass: tier-3 reads are
    disk-I/O-bound, so the second hash costs no extra read, and every
    fully-hashed file gains a permanent cloud-comparable key. Manifests
    carry an `md5` column (tolerated when null by all consumers); resume
    lines extend to `sha256:<hex>|md5:<hex>`; the legacy fp-form is
    still honored. Known gap: entries confirmed BEFORE 1.7 carry
    sha256 only - they can be re-hashed on demand, or accepted as-is
    (the cloud side re-derives MD5 at upload time anyway).
17. **Bitrot detection, in three layers.** Visible JPEG "block errors"
    are displaced 8x8 macroblocks: corrupted bytes in the huffman stream
    make the decoder resync at the next marker. Rot preserves file
    SIZE (bits flip, length does not change), which powers a cheap
    suspect filter: same size + different hash + same name/EXIF.
    Layer 1: completing stage 3 (`--resolve` WITHOUT `--no-confirm`)
    turns every same-fingerprint probable-duplicate pair into either
    content-confirmed or a SPLIT - same size, same fp, different SHA
    = near-certain rot pair on the old disks, good copy identified by
    comparison. Layer 2: at merge time the puller computes full SHA
    inline, so rotted copies fail to match their same-size archive
    twins and surface as suspicious "new" files. Layer 3: the
    perceptual-hash report (decision 12) pairs rot copies with their
    intact twins across ALL sources; the human keeps the good one.
    Uploads preserve corrupt bytes faithfully: `--checksum` protects
    the pipe, not the content.
18. **Content catalog (planned).** The project already records
    everything needed to answer "where does content X live?" (manifests,
    md5.cache, cloud listings, audit CSVs, the SQLite index) - but
    scattered across machines and formats. A consolidated catalog
    (catalog.db, built on the Linux box at finalize) joins per-file
    hashes, sizes, names, EXIF dates, and EVERY known location: local
    archive, each old disk, the Seagate, phone timeline, Sync, cloud
    paths. Queries by hash / name / size / date power the rot hunt
    (find all copies of X and their per-copy hashes), duplicate
    understanding, and "which disk was that photo on" archaeology.
    The catalog also carries each image's PERCEPTUAL key (dHash,
    optional color-layout grid as secondary confirmation - color
    histograms are rejected as a primary key: structure-blind and
    unreliable at thumbnail scale). That makes the catalog a
    resolution service: thumbnail in, file identity out.
19. **Roadmap** (design direction, not commitments):
    - Cloud-to-local RESTORE: a reverse cloudsync - list the cloud,
      diff against the local index, download what exists only in the
      cloud (phone trove ingestion into the local archive; full
      account restore after a loss).
    - Cloud tree organization: reorganize MediaArchive into the
      year/month structure natively used by the phone timeline -
      driven from the FINAL local archive structure (post-finalize),
      so the cloud mirrors the curated tree rather than inventing
      one. Server-side move if the backend supports it; otherwise
      copy-then-delete with dedup protection at every step.
    - Cross-platform hardening: the Python tools are stdlib and
      OS-neutral in principle; verify on macOS (the third reader of
      the exFAT archive) and document per-OS runbooks. The C# indexer
      stays Windows-bound by design (NTFS).
    - Mobile harvesting: rclone runs under Termux on Android, so a
      phone with a card reader could run cloudsync directly against
      the registry; iOS needs the Files/Shortcuts route. Exploration
      item, low priority while desktops work.
    - GUI layer (Asgeir's addition, Dec 27): a graphical front end
      over the CLIs - path selection, variable setting, one-click
      runs of the pipeline stages (shell scripting is not human
      friendly). BROWSES with thumbnails: local thumbs generated from
      the archive, cloud thumbs via the Jotta API (cf. mifi/jotta
      for API patterns). Thumbnail-to-file resolution rides the
      perceptual-key lookup: dHash the thumbnail, nearest-neighbor
      against the catalog's phash column (a 160x120 thumb matches
      its full-size original within ~0-4 Hamming bits; below ~32x32
      signatures get noisy; cropped thumbnails need the face-embedding
      layer). Include an AI ASSISTANT pane: natural language -> the
      right pipeline command, because this pipeline's complexity is
      exactly what agents handle well. Safety boundary: the assistant
      proposes, the human confirms anything destructive; read-only
      actions may run directly. Design principle: the CLI stays the
      engine and remains scriptable - the GUI is a thin, replaceable
      client, never the only interface.

20. **The delete list: cloud trash as a NEGATIVE reference set**
    (cloudsync 1.4). Deliberately deleted cloud content is harvested
    from the trash area into a delete-block set: any file whose MD5
    matches is NEVER uploaded from any source (recorded in
    skipped-as-trash.csv), so deletions stick instead of resurrecting
    from some local copy at the next harvest. The set saves to
    trash-md5.txt and is shared across machines via the registry -
    one list, every harvester honors it. Pointed at the LOCAL archive
    as the source, the same mechanism produces the local delete
    report (archive files whose content is in cloud trash); acting
    on it stays a human decision (report-first, never auto-delete).
    Priority order matters: the live-cloud set wins over trash
    (content both live and trashed is still backed up - a skip, not
    a suppression), trash wins over local-dupes. Re-harvest after
    deleting new batches: rclone cloud deletions land in trash, so
    their MD5s join the set automatically at the next run.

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

Tests T3b to T6 run entirely on Linux with synthetic data and were executed
against the current code. T1, T2, T3 run on the Windows PC. T7 is the
real-world pilot.

### T1 — Indexer compile and run (Windows, required first)

```
C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /out:diskindexer.exe diskindexer.cs
```

**Pass:** compiles with zero errors. If it does not, stop and fix before
anything else; nothing else can be trusted until the indexer compiles.

### T2 — Indexer ENUMERATE mode on a fixture folder (Windows)

Automated: `powershell -ExecutionPolicy Bypass -File tests\t2-test.ps1`
(builds its own fixture). Manual equivalent: run the indexer on a folder with
duplicate `a.jpg` copies in different folders, `screenshot.png`, `film.mov`,
`bild æøå.jpg`, a 0-byte `empty.jpg` and one unique-size `unique.jpg`.

```
diskindexer.exe C:\T2 C:\T2out mydisk
```

**Pass criteria:**
- `manifest-mydisk-photos.jsonl` has a `_meta` first line (disk/drive/root/
  stage), then 6 records, EVERY record with `fp` and `sha256` null:
  enumeration is metadata-only, no file was opened.
- `manifest-mydisk-clips.jsonl` lists `film.mov` only; no `[archives]`
  manifest; `screenshot.png` absent; the `æøå` path intact (UTF-8).
- No `resume-mydisk.tsv` (enumerate mode never hashes).
- `errors-mydisk.txt` exists and is 0 bytes (BOM-free).

### T3 — Indexer RESOLVE mode on two synthetic disks (Windows)

Automated: `powershell -ExecutionPolicy Bypass -File tests\t3-test.ps1`
(builds TWO fixture disks with a small duplicate trio, a >128 KB cross-disk
duplicate pair, cross-disk empty files and unique-size files).

```
diskindexer.exe C:\T3a C:\T3out mydisk3a
diskindexer.exe C:\T3b C:\T3out mydisk3b
diskindexer.exe --resolve C:\T3out
```

**Pass criteria:**
- Small trio: `fp = "sha256:..."` equal for all three, matching an
  independent `Get-FileHash` (fully hashed for free).
- Large cross-disk pair: identical `p64:` fingerprints on both disks, then
  full `sha256` confirmed equal on both.
- Cross-disk empty files: empty-input SHA constant, never read.
- Unique-size files: `fp`/`sha256` stay null (never opened).
- Resolve exit 0; with a manifest for a non-attached disk: exit 1, that disk
  reported pending, its records untouched; a re-run reuses fingerprints.

### T3b — Puller on synthetic manifests (Linux)

Automated: `python3 tests/t4-puller-test.py` (builds its own fake shares
and manifests, runs pull/resume/strict-gate/allow-unconfirmed/finalize,
44 checks). Manual equivalent:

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

### T8 — Local disk merge (Linux)

`tests/t8-localindex-test.py`: merging a locally mounted disk into an existing
archive, end to end. Phase 1: localindex produces per-stage manifests with
backslash paths; unique-size files stay fingerprint-less (orphans);
size-colliders carry full sha256; content already in the archive is dropped
from the manifest and appended to duplicates.csv mapped to its archived
winner. Phase 2: the puller share-matches the local dir, dedups within the
disk, never re-copies the archived file, and state/duplicates.csv stay
consistent. 22 checks; must pass before merging a real partition.

### T7 — Real-disk pilot

One real disk, full procedure from RUNBOOK.

**Acceptance:**
- Indexer completes without growing `errors-*.txt` (or every error explained).
- Pull ends with `failed 0`, or every entry in `pull-errors.jsonl` understood
  (re-index and retry each; a source-changed file must hash-match on retry).
- Spot check: 10 random files from `index.db` open and display correctly;
  sizes match manifest; every duplicate in `duplicates.csv` verified identical
  to its winner by content.

### T9 — Cloud upload preparation (Linux)

`tests/t9-cloudsync-test.py`: cloudsync with a stub rclone. The remote MD5
listing is parsed; content already in the cloud (matched by MD5, not path) is
skipped and mapped to its remote path; duplicates within and across sources
are skipped (earlier source wins); upload lists are exact per source with
remote subpaths; printed rclone commands carry --files-from and --checksum;
the MD5 cache makes reruns free. 13 checks; must pass before a real upload.

## 8. Known limitations and future work

- Near-duplicate detection (same photo, different bytes) remains a
  separate post-migration perceptual-hash report (decisions 12, 17);
  visible bitrot is now a documented reality on two sources (NTFS disk,
  Seagate Bilder).
- Pre-1.7 confirmed groups carry SHA-256 but no MD5 (decision 16 gap).
- The Photos and Sync Jotta mountpoints are listing-quirky on this
  account (root recursion dead on Photos; `lsf --hash` never surfaces
  MD5s) - audits use per-month `lsjson --recursive --hash` (the account
  house rule, RUNBOOK section 10).
- Clips on the archive side are not cloud-listed until the full-cfg
  cloudsync pass runs; clip duplicates between local-only archive
  content and a new source can therefore upload as "new" (harmless:
  dedup catches them at archive-merge).
- Duplicate winners with equal path length are picked lexicographically
  (arbitrary but recorded).
- exiftool runs one batch per stage; on very large libraries a chunked
  invocation would bound memory.
- Roadmap items live in decision 19 (cloud restore, cloud tree
  reorganization, cross-platform, mobile harvesting).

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
