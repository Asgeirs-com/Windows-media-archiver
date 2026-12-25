# windows-media-archiver

Tools and design for migrating family photos and videos from different source
disks onto a new external exFAT harddisk, or a Cloud. Via a Linux machine: global
three-tier dedup, verified transfers, EXIF-date organization, and a index.

| File | What it is |
| --- | --- |
| [DESIGN.md](DESIGN.md) | Architecture, data contracts, design rationale, test procedures (T1-T8) |
| [RUNBOOK.md](RUNBOOK.md) | Step-by-step operation, Windows and Linux, incl. troubleshooting |
| [mediatypes.cfg](mediatypes.cfg) | What gets indexed (stages + extensions). Edit here, deploy to both machines |
| [indexer/diskindexer.cs](indexer/diskindexer.cs) | Windows indexer: enumerate + `--resolve [--no-confirm]` global dedup (build 1.6) |
| [indexer/collision-report.cs](indexer/collision-report.cs) | Live dedup assessment from manifests; safe while resolve runs (Windows, csc.exe) |
| [puller/diskpuller.py](puller/diskpuller.py) | Linux puller + finalizer; --threads N, --prefer-disk; legacy fp hashes verified (Python 3.8+) |
| [puller/localindex.py](puller/localindex.py) | Merge a locally mounted disk (old NTFS partition) into the archive: manifests + archive-aware dedup (Python 3.8+) |
| [puller/cloudsync.py](puller/cloudsync.py) | Prepare deduplicated Jottacloud uploads via rclone: global remote-MD5 skip, cross-source dedup, cached (Python 3.8+) |
| [puller/mount-shares.sh](puller/mount-shares.sh) | Mount every Windows share in one command (POSIX sh) |
| [puller/bench-pull.py](puller/bench-pull.py) | Measure pull throughput; --threads N to test parallel scaling |
| [tests/t2-test.ps1](tests/t2-test.ps1) | T2: enumerate-mode contract, Windows (asserts build version) |
| [tests/t3-test.ps1](tests/t3-test.ps1) | T3: resolve-mode contract, Windows (two disks + pending case) |
| [tests/t4-puller-test.py](tests/t4-puller-test.py) | T4: puller suite incl. threads, prefer-disk, legacy hashes, failure recording + mount gate, Linux (44 checks) |
| [tests/t8-localindex-test.py](tests/t8-localindex-test.py) | T8: local disk merge, localindex + puller end-to-end, Linux (22 checks) |
| [tests/t9-cloudsync-test.py](tests/t9-cloudsync-test.py) | T9: cloudsync suite with a stub rclone, Linux (13 checks) |

**Pipeline:** enumerate each disk on Windows (or `localindex.py` for a disk
mounted on Linux) -> resolve/dedup globally -> mount all shares -> pull unique
files with inline verification -> finalize on Linux into EXIF-date folders +
`index.db` + `duplicates.csv` + `provenance.csv`.

**Current build: diskindexer 1.6, localindex 1.2 (2026-12-17).**
