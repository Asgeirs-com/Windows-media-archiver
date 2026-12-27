
# DESIGN: Family Media Archive and Migration (v3)

Version 2 restructured this document around the A-D lifecycle
(section 2, with figures) and a function reference (section 3),
as the system now spans multiple OSes, machines and the cloud.
Version 3 is the expert design review pass: contracts, tests and
the repository layout are re-synced with the code as built
(diskindexer 1.7, cloudsync 1.4), the decision-8/24 boundary is
made explicit, machine-neutral wording is applied per the
portability doctrine, and the findings are listed in the section
10 changelog. Decisions keep their stable numbers (1-25).

## 1. Scope

The system migrates, deduplicates, verifies, backs up and curates
family media across sources, machines and OSes. WHAT counts as media
is a user selection, not a design constant: stages and extensions are
configured per machine in mediatypes.cfg, and the current selection
is documented as a snapshot in section 2.B (captures in; screenshots
and downloads out). This section states only the constants:

Always in scope: dedup by content hash, integrity verification,
provenance tracking, crash resumability on every side.

Never in scope: backup of system files, writing anything to source
disks (all source access is read-only).

v2 note: the original document was OS-centric (Windows index, Linux
pull) because that was the task. The system is now multi-OS by design:
scrapers are per-OS (A), core services are cross-platform (B); see
section 2 for the A-D breakdown and section 3 for functions.


## 2. System overview: the A-D lifecycle breakdown

The system is one pipeline, read two ways. This section is the LIFECYCLE
view: where content is in its journey (A to D). Section 3 is the
FUNCTION view: which capability runs where, on any OS. For the
concrete current implementation, the original architecture drawing
and the component map are preserved at the end of this section.

```mermaid
flowchart LR
  A["A. SCRAPERS<br/>per-OS harvest"] -->|"manifests, md5 sets"| B["B. CORE SERVICES<br/>cross-platform<br/>settings, catalog, archive,<br/>push, GUI"]
  B -->|"content keys"| C["C. DEDUP<br/>byte + perceptual"]
  B -->|"verified copies"| D["D. MULTI-BACKUP<br/>cloud + local sync,<br/>restore, trash lifecycle"]
  C -->|"what to keep"| D
  D -->|"delete list, listings"| C
```

### A. Media scrapers (optimized per OS)

Reading sources is OS-specific by nature: NTFS belongs to Windows,
local Linux disks to Linux, the cloud to rclone. The scraper layer's
contract is the same everywhere: turn a source into MANIFESTS and
content keys, cheaply, read-only, crash-resumable.

```mermaid
flowchart TD
  A1["diskindexer.exe - Windows<br/>NTFS enumerate, tiered hashing,<br/>md5 + sha + phash (1.7/1.8)"] --> M["JSONL manifests"]
  A2["localindex.py - Linux/macOS<br/>local disks to the same manifests"] --> M
  A3["cloudsync.py - ANY OS<br/>harvests any attached source,<br/>dedups against cloud + registry"] --> S["md5 sets, audit CSVs,<br/>upload lists"]
  A4["mobile - future<br/>Termux + rclone"] -.-> A3
  M --> S
```

### B. Core services (designed to run on Mac, Win, Linux)

Everything that is not source-specific is OS-agnostic by design:
settings, stage definitions (mediatypes.cfg), the manifest and state
contracts, the content catalog, archive management (pull, finalize,
index), push to backup disk and cloud, and the photo-management GUI
frontend. The Python services are stdlib-only (plus exiftool/ffprobe
externals per OS); the GUI is a thin client over the CLIs.

**User-selected datatypes (snapshot of mediatypes.cfg, the
authoritative copy lives in the repo):**

| Stage | Handler | Current selection (Asgeir) |
| --- | --- | --- |
| photos | exif | jpg, jpeg, heic, heif, arw - camera/phone captures, scans |
| clips | video | mov, avi, mp4, avchd, dv, mod, tod - camera clips |
| archives | none (commented out) | zip, rar, 7z - a later analysis pass |

Excluded by this selection (deliberate): PNG, BMP, GIF, WebP, PSD,
MKV, WebM, FLV, VOB - screenshots, downloads, ripped video. First
stage claiming an extension wins (decision 10); the config is the
contract between machines.

```mermaid
flowchart TD
  CFG["mediatypes.cfg<br/>+ settings"] --> IDX["indexing, catalog"]
  IDX --> CAT["content catalog<br/>keys, paths, tags, locations"]
  CAT --> GUI["photo management GUI<br/>browsing, selection, purge"]
  IDX --> PUSH["push to backup disk<br/>+ cloud (cloudsync, rclone)"]
  PUSH --> CAT
```

### C. Dedup

Two duplicate populations, one ladder each (decision 12): byte-exact
via size/fingerprint/full-hash tiers, near-duplicates via perceptual
keys. The cloud listing, the registry, and the delete list make dedup
ACCOUNT-global rather than source-local.

```mermaid
flowchart TD
  F1["tier 1: size<br/>(free, never read)"] --> F2["tier 2: 16KB head<br/>(one seek)"]
  F2 --> F3["stage B: 128KB head+tail"] --> F4["tier 3: full sha256 + md5<br/>(+ dHash 1.8)"]
  R["registry md5s<br/>(phone, sync, trash)"] --> F4
  T["delete list<br/>(trash md5s)"] --> X["SKIP / never re-push"]
  F4 --> X
```

### D. Multi-backup management and sync

The cloud is one location among several; the local archive is the
system of record. This stage owns backup symmetry: push, restore,
multi-machine harvesting, and the deletion lifecycle (trash harvest,
delete list, hunt-and-destroy - section 3.4).

```mermaid
flowchart LR
  LOC["local archive<br/>(system of record)"] <-->|"cloudsync / restore"| CLD["cloud<br/>(safety net)"]
  CLD -->|"trash harvest"| DL["delete list<br/>trash-md5.txt"]
  DL -->|"never re-push"| CLD
  DL -->|"registry share"| OTHER["other machines"]
  CAT["catalog: every location"] --> HD["hunt-and-destroy<br/>(tag, purge, verify)"]
```

### Current implementation map (concrete view)

The original concrete architecture:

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

Component map:

| File | Runs on | Role |
| --- | --- | --- |
| `indexer/diskindexer.cs` | Windows | Enumerate configured stages, hash dedup candidates, write JSONL manifests. Zero install: compiles with the .NET Framework `csc.exe` already on the machine (C# 5 compatible). |
| `puller/localindex.py` | Linux | Enumerates a locally mounted disk (old NTFS partition) into standard manifests, dedup-aware of the archive via the pull state; full-sha colliders, archive duplicates reported not re-copied. |
| `puller/cloudsync.py` | any OS (Python stdlib) | Prepares deduplicated rclone uploads to Jottacloud: global remote-MD5 skip, cross-source dedup, cached MD5s, extra reference sets (`--md5-file` local, `--md5-remote` cloud registry), live hashing panel; rclone does the verified transfers. Runs on ANY machine with the disk attached - the cloud itself is the dedup reference. |
| `gui/mediaarchiver-gui.py` | any OS (Python stdlib) | Thin LOCAL WEB GUI over the CLIs (decision 19): form-based one-click runs with live streaming output, manifest browsing with filters and on-disk preview, AI assist pane (propose/confirm). Loopback-only (127.0.0.1); the browser does all image decoding - no Pillow, no installs. |
| `puller/diskpuller.py` | Linux | `pull`: verified, resumable, dedup-aware copy from SMB. `finalize`: metadata pass, EXIF-date reorganize, SQLite build. Python 3.8+, standard library only. |
| `mediatypes.cfg` | both | Stage definitions (extensions + handler). Must stay identical on both machines. |
| `RUNBOOK.md` | both | Operational procedure, start to finish. |
| `DESIGN.md` | (this file) | Design rationale and test procedures. |

## 3. Function reference

Functions cut across the lifecycle. Each names its tools, its data,
and the governing decisions.

### 3.1 Hashing

The project uses several content keys on purpose; each answers a
different question at a different cost (decision 16).

#### 3.1.1 SHA-256 - identity of record

Full-content hash used by the whole merge pipeline: pull-time inline
verification, collider confirmed-split logic, state file, catalog.
Computed on Windows (diskindexer tier 3) and inline on Linux (puller).

#### 3.1.2 MD5 - the cloud currency

Jotta serves MD5, not SHA: every cloud comparison (listings, uploads,
`--checksum` transfers, the registry, the delete list) speaks MD5.
Since tier-3 reads are disk-bound, stage 3 computes BOTH hashes in one
pass (diskindexer 1.7) - the second key is free.

#### 3.1.3 Perceptual keys - dHash/pHash, color layout

Same photo, different bytes (re-encodes, edits, bitrot): decision 12.
dHash/pHash capture structure at thumbnail scale (a 160x120 thumb
matches its original within ~0-4 Hamming bits); a small color-layout
grid is the secondary confirmation. Color HISTOGRAMS are rejected as a
primary key: structure-blind and weak at thumbnail scale. Store per
image in the catalog (decision 18); a 1.8-era indexer may compute dHash
during stage 3 for decodable images at near-zero cost.

#### 3.1.4 Partial fingerprints - h16 / p64

The 16KB head and 128KB head+tail fingerprints are the tier-2 keys:
enough to group probable duplicates cheaply, never enough to prove
equality (a same-fp different-sha pair is a SPLIT - and, if sizes
match, a bitrot suspect: decision 17).

#### 3.1.5 SHORTCUT - cloud-served MD5

Never re-hash what the cloud already hashed: cloudsync reads the
remote MD5 listing (and the registry) BEFORE hashing a source, so
content already uploaded anywhere is identified for the cost of a
listing, not a read. This is the single biggest saving in the cloud
tier: on the Seagate, 359,322 of 370,576 files were resolved without
transferring anything.

### 3.2 Inventory and polling

Every audit starts with a listing. House rules (RUNBOOK section 10):
`lsf --hash` never surfaces MD5s on the Photos/Sync mountpoints of
this account; `lsjson --recursive --hash` always does; root recursion
is dead on Photos (walk per month folder). The registry (decision 14)
extends inventory to blind-spot areas; the trash harvest (3.4)
extends it to deleted content.

### 3.3 Verification

End to end: enumeration is metadata-only; fingerprints are partial
reads; full hashes verify; the puller computes SHA inline while
copying (bytes are in RAM anyway) and checks it against the manifest;
cloud transfers run with `--checksum`. Verification protects the
PIPE - content-level corruption (bitrot) is a separate problem with
its own program (decision 17).

### 3.4 Deletion and purge: trash, delete list, hunt-and-destroy

Deletion is a first-class pipeline function, not an afterthought.

- TRASH HARVEST + DELETE LIST (decision 20, cloudsync 1.4): the cloud
  trash is a negative reference set; matching files are never
  re-pushed from any source, on any machine, via the shared registry.
- HUNT-AND-DESTROY (decision 21): sensitive material gets a catalog
  tag; the purge is catalog-driven (every known location), auditable
  (re-query proves completeness), and ends in the delete list so it
  can never return.
- Secure-delete reality in the SSD era (decision 21): per-file
  overwrite is meaningless on SSDs (wear leveling, FTL remaps) and
  unverifiable in the cloud. The honest chain is: delete every live
  copy -> purge the cloud TRASH (the trash is the cloud's real
  holding cell; emptying it is the real delete) -> rely on TRIM plus
  time on SSDs -> for future archive disks, full-disk encryption
  makes "destroy the key" the one guaranteed sanitizer. What the
  system adds is COMPLETENESS: the catalog knows every location, so
  a purge is provably exhaustive rather than hoped-for.

### 3.5 Photo management: the GUI

The problem that demands a GUI (decision 19 roadmap): tens of
thousands of unwanted photos sit in the cloud, and the provider's
app offers no real selection machinery - no path patterns, no
source-path filtering, no metadata queries, no batch tagging.

The GUI is a thin client over the CLIs and the CATALOG:

- QUERY: source-path patterns (everything from one disk or folder),
  EXIF metadata (camera, date ranges), size/type/hash, provenance,
  classification tags, perceptual groups (near-dup clusters), and
  EXIF PRESENCE (decision 24: files with no capture date surface as
  likely non-family content - a ranking signal, never a verdict).
- BROWSE: thumbnails per the thumbnail economy (decision 25) -
  embedded EXIF thumbs first, harvested Thumbs.db second, cloud
  previews third, local generation last; identity resolves through
  the catalog's perceptual keys (decision 18).
- SELECT and ACT: batch delete-from-cloud (undoable until the trash
  is purged), tag hunt-and-destroy, export selection lists.
- CLASSIFY (decision 22): offline models on the archive machine tag
  photos (boats, goats, documents, receipts...) and cluster faces;
  tags land in the catalog; filters use them. The trash cleanup at
  scale becomes "filter, review, delete" instead of manual singling.
- ASSIST: the AI assistant pane - natural language to the right
  pipeline command, propose-and-confirm for anything destructive.

STATUS: v1 is implemented (`gui/mediaarchiver-gui.py`, stdlib
http.server + vanilla-JS page in one file, loopback only). Tabs:
RUN (path settings, scan/resolve/pull/finalize/cloudsync forms,
live output console; commands are assembled SERVER-side from
whitelisted tools - the browser never sends executables), BROWSE
(load a manifests dir, filter by disk/stage/name/EXIF/blocks,
preview photos straight from the source disk with traversal
containment enforced), ASSIST (with MISTRAL_API_KEY it proposes
the exact invocation, which you review and run through the same
validated path; without a key it shows local help). Not yet in
the GUI: D-stage destructive operations (cloud delete, trash
purge) - those stay CLI-run, deliberately, until the catalog
exists to make them report-first.

### 3.6 The content catalog

Decision 18: one queryable place that answers "where does content X
live, and what is it?" - hashes (sha, md5, phash), names, sizes, EXIF
dates, first-read camera identity, EXIF presence and metadata-block
census EXIF/XMP/IPTC (decision 24),
tags, and every known location across all disks, machines, and
the cloud. The rot hunt, near-dup report, GUI filtering, restore
diffs, and hunt-and-destroy are all catalog clients. It is built at
finalize time from the state files, manifests, listings, and audit
CSVs the pipeline already produces.

## 4. Data contracts

**Manifest** (`manifest-<label>-<stage>.jsonl`, UTF-8, one object per line):

```json
{"stage":"photos","path":"Users\\asgeir\\Pictures\\IMG_001.jpg","ext":"jpg",
 "size":3041255,"mtime":"2011-07-15T10:00:00Z","fp":"p64:9f2a...c1",
 "sha256":null,"md5":null,"err":null}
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
- `md5`: the cloud-tier key (diskindexer 1.7+), emitted by the writer as
  `null` for every record until stage 3 fills it; absent in pre-1.7
  manifests and tolerated as null by all consumers. Planned 1.8 columns
  (`phash`, `exif_date`, `make`, `model`, `blocks`) follow the same
  null-tolerant convention: writers always emit the key, readers treat
  absent as null.
- `err`: fingerprint/hash error text, or `null`. A file with `err` is still
  copied later; it just cannot be dedup-checked.
- `<label>`: drive letter + NTFS volume serial (e.g. `D-4A1B2C3D`). Two
  physical disks that both carried letter `D:` can never be confused.

**Resume file** (`resume-<label>.tsv`): `escaped-relpath<TAB>value`, appended
after every successful fingerprint or full hash. `value` grammar:
`p64:<hex>` (partial fingerprint), `sha256:<hex>` (pre-1.7 full hash),
`sha256:<hex>|md5:<hex>` (1.7+ full hash, both keys), or a legacy bare hex
from pre-fingerprint runs; consumers strip anything after `|` before
using fp/sha fields. A crash loses at most the line in flight.

**State file** (`copied.jsonl`, archive machine): one JSON object per copied file:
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
   ever sits in the manifest loop. (Amended by decision 24: a minimal,
   bounded, hand-rolled scanner with fail-safe bail-out is the sanctioned
   exception; exiftool-class parsers remain outside the scrape loop.)
   Dedup-first also means metadata is extracted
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
    (catalog.db, built at finalize time on the archive machine - portable per
    decision 23) joins per-file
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
27. **The workspace: one portable folder, everything derived (GUI 3.0).**
    The v1/v2 GUI exposed the system's plumbing (a form of paths per
    tool) instead of the user's mental model. The fix is a WORKSPACE:
    one folder holding everything by convention - manifests/, state/,
    index/, reports/, config/ (+ optional software/ and archive/) and
    a workspace.json that carries the few external facts (archive
    location, rclone remote, registry, trash). Every path the
    pipeline needs is DERIVED from the workspace root; nothing is
    configured twice. Setup is one action (Create in the GUI, or
    `mediaarchiver-gui.py --init <folder>` from the shell). The
    GUI's main screen is now the five-step PIPELINE - scan disks ->
    dedup+harvest -> copy to archive -> finalize -> cloud backup -
    with status chips inferred from workspace state, and only
    genuinely variable inputs visible (disk root, label, source
    root, cloud subpath). Platform ambiguity is gone: the scanner is
    chosen automatically (diskindexer.exe on Windows, localindex.py
    on Linux/macOS, which hashes and dedups inline - resolve is
    Windows-only and says so honestly). Settings that travel live
    in workspace.json INSIDE the collection; the workspace is the
    portable unit (on a backup disk, moving machines carries
    everything); "make self-contained" copies the repo in. The
    scattered /srv-style layouts are deprecated in favor of one
    root (runbook section 14 documents the layout and init).
    - GUI layer (Asgeir's addition, Dec 27; v1 BUILT Dec 27:
      gui/mediaarchiver-gui.py): a graphical front end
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
21. **Hunt-and-destroy, and secure-delete honesty.** Sensitive
    material gets a "hunt-and-destroy" tag in the catalog. The purge
    is catalog-driven: every known location of the content (local
    archive, every source disk, every cloud area) is purged, then the
    cloud TRASH is emptied (the trash is the real holding cell -
    deleting to trash is not deletion), then the delete list blocks
    any resurrection from an unvisited copy. Completeness is provable
    by re-querying the catalog. Secure-delete reality is documented
    instead of pretended: per-file overwrite is meaningless on SSDs
    (wear leveling, FTL remaps, spare cells) and unverifiable in the
    cloud; SSDs rely on TRIM plus time; the one guaranteed sanitizer
    for future archive disks is full-disk encryption with key
    destruction; cloud-side, trash purge plus limited backup
    generations is the honest ceiling. The system's contribution is
    exhaustive, auditable location knowledge - not shredder theater.
22. **Classification layer: tags for browsing and bulk cleanup.**
    Post-migration, offline, on the archive machine: a
    CLIP-style zero-shot classifier tags photos (boats, goats,
    documents, receipts, screenshots...) and a face-embedding model
    clusters people. All processing is local - family photos never
    leave the house; no cloud API sees a face. Tags and clusters land
    in the catalog; the GUI (3.5) filters on them. Primary early
    use case: identifying the tens of thousands of unwanted photos at
    scale - "show me everything tagged receipt or screenshot from
    disk M-2A70AD0D" replaces manual singling out, and selection
    feeds the batch delete and hunt-and-destroy flows.
23. **Portability doctrine: OS-bound only where the OS IS the point.**
    The v1 decisions read more Linux-bound than the system needs to
    be. Bound by necessity: the C# indexer (Windows, because NTFS -
    decision 1) and the full metadata pass with exiftool/ffprobe
    (the archive machine is the go-to, but not a monopoly -
    decision 8). Portable by design: EVERYTHING in stages B, C and
    D - polling and listing, indexing, the catalog, dedup
    bookkeeping, cloudsync, push to external disk and cloud - is
    Python stdlib and runs on Windows, macOS and Linux alike. The
    manifest/state/config contracts are the portability mechanism:
    no component cares which OS wrote the file it reads.
    Corollary: new code lands portable unless it touches an
    OS-specific API, and OS-specific work lands behind a stage-A
    scraper interface.
24. **First-read metadata harvest, and EXIF absence as a signal.**
    The per-image metadata database is a gold nugget of the whole
    solution - so the original shoot date and camera identity
    deserve extraction in the FIRST read, not only at finalize.
    The decision-8 boundary is kept: no format parser
    (exiftool-class) ever sits in the scrape loop. Instead a
    MINIMAL, BOUNDED, hand-rolled EXIF scanner: for colliders, the
    JPEG APP1 segment (DateTimeOriginal, Make, Model) lives inside
    the 16KB head the pipeline ALREADY reads in stage A -
    extraction is free; for unique-size files, one bounded head
    read (<= 64KB, one seek, the stage-A cost class) buys the date
    for every remaining file. The scanner bails on anything
    unexpected: malformed input yields null, never an error, never
    a hang - fail-safe by construction. The fields land in the
    manifest (exif_date, make, model) and flow to the catalog.
    Bonus signal: the ABSENCE of a capture date is a strong prior
    that a file is not an original family capture (camera photos
    virtually always carry one; downloads, screenshots and
    re-encoded forwards typically do not) - stored as a catalog
    field and used for GUI ranking and classification. A SIGNAL,
    never a verdict: scanned family images and EXIF-stripping
    editors are real, so absence ranks suspicion, it never
    deletes.
    The same bounded head scan performs a METADATA-STANDARDS census:
    JPEGs can carry three industry-standard blocks, all within the
    head region - EXIF (camera capture data), IPTC-IIM (the press/
    photo-agency standard: caption, keywords, byline) and XMP
    (Adobe's ISO 16684 platform, where editors write ratings,
    keywords, people tags; modern IPTC is XMP-based). The scanner
    records block PRESENCE and a few cheap fields (XMP CreatorTool,
    rating). Presence of XMP/IPTC is itself a catalog signal - the
    POSITIVE mirror of EXIF absence: a deliberately edited or
    professionally curated photo, a strong KEEP prior. Notably,
    Picasa and Windows Photo Gallery wrote FACE RECTANGLES into XMP,
    so old family libraries may carry pre-existing people tags the
    classification layer can adopt years early.
25. **Thumbnail economy: harvest, never generate when a harvest
    exists.** The GUI needs thumbnails at scale; generating them for
    hundreds of thousands of images is expensive and pointless when
    the sources already hold them. Precedence:
    1. EMBEDDED EXIF thumbnails - camera JPEGs carry one inside the
       APP1 segment, within the head the decision-24 scanner already
       reads: extraction rides the first-read harvest for free.
    2. Thumbs.db on source disks - XP-era family disks carry a
       per-folder Thumbs.db (plain OLE compound file, readable
       without the owning machine). Scrapers record them when
       encountered; the pull copies them read-only into a thumbs/
       provenance area. Forensic bonus: a Thumbs.db can hold a
       thumbnail of a file too corrupt to decode - or of a file
       deleted after the cache was built.
    3. Cloud-served thumbnails - the Jotta API serves previews
       (cf. mifi/jotta); the GUI lazy-fetches and caches them
       permanently, keyed by content hash.
    4. LOCAL GENERATION - the last resort, only for images with no
       harvestable thumbnail.
    Every cached thumbnail is keyed by content hash and registered
    in the catalog's thumbnail cache; identity resolution still
    goes through the perceptual-key lookup (decision 18). Honest
    gap: macOS sources hold no per-folder thumbnail store
    (.DS_Store is layout metadata only) - those fall through to
    sources 1, 3 and 4. Picasa .picasa.ini files (face rects,
    decision 24) are harvested alongside Thumbs.db when present.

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
| Cloud listing/trash unreachable | Warning, run continues without that set (stale-safe); house-rule ladder in RUNBOOK 10/12 |
| Cross-origin request to the GUI | Origin guard: 403 (loopback + same-origin only; CSRF impossible from a remote page) |
| Credential value in tool output | Redacted from the GUI console (env KEY/TOKEN/SECRET/PASSWORD values) |
| Finalize state/db count mismatch | Validated after commit; WARNING printed - investigate before trusting the index |
| mediatypes.cfg drift between machines | GUI displays the config sha256; compare across machines at a glance |
| rclone config copied between machines | Forbidden: Jotta token-family reuse breaks BOTH machines; each machine authenticates itself |

## 7. Test procedures

All Python-side tests (T3b-T6, T8, T9) run on synthetic data they build
themselves and were executed against the current code on Linux; T10 moves
them to all three OSes. T1, T2, T3 run on the Windows PC. T7 is the
real-world pilot. Windows-side test expectations below are updated for
diskindexer 1.7 (the md5 column); 1.8 will extend them again.

### T1 - Indexer compile and run (Windows, required first)

```
C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /r:System.Drawing.dll /out:diskindexer.exe diskindexer.cs
```

**Pass:** compiles with zero errors. If it does not, stop and fix before
anything else; nothing else can be trusted until the indexer compiles.

### T2 - Indexer ENUMERATE mode on a fixture folder (Windows)

Automated: `powershell -ExecutionPolicy Bypass -File tests\t2-test.ps1`
(builds its own fixture). Manual equivalent: run the indexer on a folder with
duplicate `a.jpg` copies in different folders, `screenshot.png`, `film.mov`,
`bild æøå.jpg`, a 0-byte `empty.jpg` and one unique-size `unique.jpg`.

```
diskindexer.exe C:\T2 C:\T2out mydisk
```

**Pass criteria:**
- `manifest-mydisk-photos.jsonl` has a `_meta` first line (disk/drive/root/
  stage), then 6 records, EVERY record with `fp`, `sha256` and `md5` null
  (1.7 emits the md5 key as null in enumerate mode): enumeration is
  metadata-only, no file was opened.
- `manifest-mydisk-clips.jsonl` lists `film.mov` only; no `[archives]`
  manifest; `screenshot.png` absent; the `æøå` path intact (UTF-8).
- No `resume-mydisk.tsv` (enumerate mode never hashes).
- `errors-mydisk.txt` exists and is 0 bytes (BOM-free).

### T3 - Indexer RESOLVE mode on two synthetic disks (Windows)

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
  independent `Get-FileHash` (fully hashed for free); since 1.7 each
  also carries an `md5` matching an independent `Get-FileHash
  -Algorithm MD5` (the dual-hash resume line is
  `sha256:<hex>|md5:<hex>`).
- Large cross-disk pair: identical `p64:` fingerprints on both disks, then
  full `sha256` confirmed equal on both.
- Cross-disk empty files: empty-input SHA constant, never read.
- Unique-size files: `fp`/`sha256` stay null (never opened).
- Resolve exit 0; with a manifest for a non-attached disk: exit 1, that disk
  reported pending, its records untouched; a re-run reuses fingerprints.

### T3b - Puller on synthetic manifests (Python)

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

### T4 - Pull resume (Python)

Re-run the T3 command verbatim.

**Pass:** `copied 0, skipped (already present) 5`; `duplicates.csv` unchanged
(no re-appended rows).

### T5 - Finalize (Python)

```bash
python3 diskpuller.py finalize --dest archive \
  --state state/copied.jsonl --db index.db --cfg mediatypes.cfg
```

**Pass criteria (observed):**
- With exiftool present: photos move into EXIF-date folders; clips without
  ffprobe stay on mtime folders with a warning; archives untouched.
- Final summary: `5 files (archives=2, clips=1, photos=2), 2 duplicate paths`.
- `files` table: 5 rows with correct stages; `duplicates` table: 2 rows.

### T6 - Config toggles (Python)

- Ship `mediatypes.cfg` as-is (archives commented out): `finalize` reports
  only `photos`/`clips` stages; a record of stage `archives` would warn
  `stage 'archives' not in config`.
- Enable `[archives]`: same run reports `archives` and treats it as `none`.

### T8 - Local disk merge (Python)

`tests/t8-localindex-test.py`: merging a locally mounted disk into an existing
archive, end to end. Phase 1: localindex produces per-stage manifests with
backslash paths; unique-size files stay fingerprint-less (orphans);
size-colliders carry full sha256; content already in the archive is dropped
from the manifest and appended to duplicates.csv mapped to its archived
winner. Phase 2: the puller share-matches the local dir, dedups within the
disk, never re-copies the archived file, and state/duplicates.csv stay
consistent. 22 checks; must pass before merging a real partition.

### T7 - Real-disk pilot

One real disk, full procedure from RUNBOOK.

**Acceptance:**
- Indexer completes without growing `errors-*.txt` (or every error explained).
- Pull ends with `failed 0`, or every entry in `pull-errors.jsonl` understood
  (re-index and retry each; a source-changed file must hash-match on retry).
- Spot check: 10 random files from `index.db` open and display correctly;
  sizes match manifest; every duplicate in `duplicates.csv` verified identical
  to its winner by content.

### T9 - Cloud upload preparation (Python)

`tests/t9-cloudsync-test.py`: cloudsync with a stub rclone. The remote MD5
listing is parsed; content already in the cloud (matched by MD5, not path) is
skipped and mapped to its remote path; duplicates within and across sources
are skipped (earlier source wins); upload lists are exact per source with
remote subpaths; printed rclone commands carry --files-from and --checksum;
the MD5 cache makes reruns free. 13 checks; must pass before a real upload.

### T10 - Cross-OS portability of the core suite (planned)

The Python-side tests (T3b, T4, T5, T6, T8, T9) must eventually run
on ALL THREE targets: Linux, macOS, and Windows Python (decision 23).
SYNTHETIC-FIRST is the standing principle: every test builds its own
fixture and never needs real family media, so the same suite runs
anywhere Python runs. Planned for the core/GUI hardening era; the
expected findings are path separators and external-tool
availability (exiftool/ffprobe), nothing architectural.

### T-GUI - GUI smoke test (Python, any OS)

```bash
python3 gui/mediaarchiver-gui.py 8899 &
# then, with a synthetic manifests dir:
curl -s http://127.0.0.1:8899/api/state                 # version + paths
curl -s "http://127.0.0.1:8899/api/manifests?dir=<dir>" # disks parsed
curl -s -o /dev/null -w "%{http_code}\n" \
  "http://127.0.0.1:8899/raw?root=<root>&path=../escape"  # MUST be 403
```

Pass: page loads; manifests parse with meta/counts; EXIF filters
match synthetic records; /raw serves a file with the right MIME
and REFUSES traversal; /api/run assembles whitelisted commands
only; the assist pane works with a key (proposals) and without
(local help). Executed against synthetic data in the authoring
environment: all pass.

## 8. Known limitations and future work

- Near-duplicate detection (same photo, different bytes) remains a
  separate post-migration perceptual-hash report (decisions 12, 17);
  visible bitrot is now a documented reality on two sources (NTFS disk,
  Seagate Bilder).
- Pre-1.7 confirmed groups carry SHA-256 but no MD5 (decision 16 gap).
- diskindexer 1.7 is pushed to the repo but NOT yet compiled on the
  Windows PC: csc build + T2/T3 rerun (asserting the 1.7 stamp) remain
  outstanding before the stage-C re-run can be trusted.
- The 1.8 gold harvest (dHash, EXIF census, Thumbs.db recording -
  decisions 24, 25) is implemented and pushed; like 1.7 it awaits the
  Windows csc build (now requiring /r:System.Drawing.dll) and the
  T2/T3 rerun asserting the 1.8 stamp.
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
Windows-media-archiver/          (github.com/Asgeirs-com)
├── DESIGN.md          <- this document
├── RUNBOOK.md         <- operational procedure (12 sections)
├── mediatypes.cfg     <- stage configuration
├── indexer/
│   └── diskindexer.cs    (1.7; csc-built per machine on Windows)
├── puller/
│   ├── diskpuller.py     (pull + finalize)
│   ├── localindex.py     (local disks to standard manifests)
│   └── cloudsync.py      (1.4: registry, delete list, live panel)
├── gui/
│   └── mediaarchiver-gui.py (local web GUI: run, browse, assist)
└── tests/
    ├── t2-test.ps1, t3-test.ps1          (Windows)
    └── t4-puller-test.py, t8-localindex-test.py,
        t9-cloudsync-test.py              (Python, synthetic-first)

Keep `mediatypes.cfg` at the repo root as the single source of truth:
edit it in the repo, then deploy the same file to every machine that
scrapes or pulls.

## 10. v3 review changelog (Dec 27, expert design review)

Findings and fixes applied in this version:

- Data contracts re-synced to diskindexer 1.7: manifest example and
  field list include `md5`; resume grammar documents
  `sha256:<hex>|md5:<hex>` and the strip-after-| consumer rule;
  planned 1.8 columns declared under the null-tolerant convention.
- Repository layout corrected to the real repo (Windows-media-
  archiver) with localindex, cloudsync and the tests/ suite;
  config deployment wording no longer assumes two machines.
- Decision 8 amended: decision 24's minimal bounded scanner is the
  sanctioned, explicitly bounded exception to "no parser in the
  loop"; exiftool-class parsers remain outside it.
- Decision 18 and the state-file contract wording made machine-
  neutral, per the decision 23 portability doctrine.
- Test section: Python-side tests relabeled (Python) not (Linux);
  T2/T3 criteria updated for the 1.7 md5 column and dual-hash
  resume line; intro states the T10 cross-OS direction.
- Known limitations now record the true current state: 1.7 pushed
  but not yet compiled on the Windows PC; the 1.8 gold harvest
  designed but not built.
- Punctuation normalized (em dashes to hyphens); phrasing fixes.

No decision numbers changed; every cross-reference elsewhere in
the project (RUNBOOK, knowledge base) remains valid.

### v3.1 external review response (Dec 27)

An external architecture review raised security and design findings;
dispositions (all verified against the actual code, fixes pushed):

| Finding | Disposition |
| --- | --- |
| GUI path traversal / LFI | Already contained: /raw enforces realpath containment; T-GUI asserts 403 on traversal. ADDED beyond it: a cross-ORIGIN guard - loopback binding alone does not stop a malicious page from issuing requests (CSRF); requests with a remote Origin header are now refused with 403 (tested). |
| Credential leakage to the GUI console | ADDED: streaming output redacts any env value whose name contains KEY/TOKEN/SECRET/PASSWORD; commands are assembled server-side and never contain credentials by construction. |
| rclone.conf sharing codified | Already law: decision 15, RUNBOOK sections 11/13 ("never copy rclone configs"). Re-affirmed. |
| JSONL parsers must tolerate missing keys | Verified MET: all three consumers are null-tolerant (diskindexer ContainsKey; diskpuller/localindex/cloudsync/GUI use .get(); the puller even handles legacy fp-less manifests explicitly). Contract: absent = null. |
| SQLite WAL on index.db | FIXED: finalize now sets PRAGMA journal_mode=WAL; plus a silent-truncation guard - state-entry count vs db-row count validated after commit, WARNING on mismatch (also answers review discussion item 2). |
| Global resolve memory footprint | Measured, not assumed: the Dec 17 real run loaded all 745k records on the actual machine and completed; staging-DB escalation is documented as a contingency (a low-RAM MACHINE problem), not a current defect. |
| mediatypes.cfg checksum across machines | IMPLEMENTED: the GUI computes and displays the config's sha256 (compare machines at a glance). |
| dHash consistency across libraries | Decision 26 (below): spec pinned, single writer, threshold matching. |

26. **Perceptual-key canonicalization: one spec, one writer,
    threshold matching.** The dHash64 SPEC is pinned: decode, scale
    to 9x8, luminance = ITU-R 601 (0.299R + 0.587G + 0.114B), 64
    horizontal comparisons in row-major order, bit 63 down to bit 0,
    16 hex chars. SINGLE WRITER: a file's phash is computed once, by
    the scraper's first-read harvest (diskindexer 1.8), and flows
    manifest -> catalog; the Linux side never recomputes an existing
    phash (a recompute under another library is a NEW key, never a
    replacement). THRESHOLD MATCHING: every lookup (thumbnail
    resolution, near-dup clustering) uses Hamming DISTANCE with a
    documented threshold - small for thumbnail identity, wider for
    near-dup review - never exact equality. Cross-library
    interpolation drift (typically 1-3 bits) is therefore absorbed
    by construction: consistency of SEMANTICS is guaranteed by the
    pinned spec, and residual bit drift is inside the match
    threshold by design.
