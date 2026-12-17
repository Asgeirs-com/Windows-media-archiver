# windows-media-archiver

Tools and design for migrating family photos and videos from old Windows hard
disks onto a new external exFAT harddisk, via a Linux machine: global
three-tier dedup, verified transfers, EXIF-date organization, and a SQLite index.

| File | What it is |
| --- | --- |
| [DESIGN.md](DESIGN.md) | Architecture, data contracts, design rationale, test procedures (T1-T7) |
| [RUNBOOK.md](RUNBOOK.md) | Step-by-step operation, Windows and Linux |
| [mediatypes.cfg](mediatypes.cfg) | What gets indexed (stages + extensions). Edit here, deploy to both machines |
| [indexer/diskindexer.cs](indexer/diskindexer.cs) | Windows indexer: enumerate per disk + `--resolve` global dedup pass (parallel, two-stage fingerprints, per-disk ETA) |
| [puller/diskpuller.py](puller/diskpuller.py) | Linux puller + finalizer (Python 3.8+, standard library only) |
| [puller/mount-shares.sh](puller/mount-shares.sh) | Mount every Windows share in one command (POSIX sh, runs under sh/dash/bash) |
| [tests/t2-test.ps1](tests/t2-test.ps1) | Automatic T2: enumerate-mode contract (asserts build version) |
| [tests/t3-test.ps1](tests/t3-test.ps1) | Automatic T3: resolve-mode contract, two disks + pending case |

**Pipeline:** enumerate each disk on Windows (metadata only, no file reads)
-> `--resolve` once with all disks attached (tier 1 size, tier 2 16 KB head then
128 KB head+tail fingerprints, tier 3 full SHA-256 only for probable duplicates;
disks worked in parallel with per-disk progress, rate and ETA) -> mount all
shares with mount-shares.sh -> pull unique files over read-only SMB with inline
verification -> extract metadata on Linux -> EXIF-date folders + `index.db` +
`duplicates.csv`.

**Current build: diskindexer 1.5 (2026-12-17).** Tests T2/T3 assert the exe
version, so a stale compile is caught immediately. When the fingerprint scheme
changes between versions, delete the resume-*.tsv files before resolving.
