# windows-media-archive

Tools and design for migrating family photos and videos from old Windows hard
disks onto a new external exFAT harddisk, via a Linux machine: content-hash
deduplication, verified transfers, EXIF-date organization, and a SQLite index.

| File | What it is |
| --- | --- |
| [DESIGN.md](DESIGN.md) | Architecture, data contracts, design rationale, test procedures (T1-T7) |
| [RUNBOOK.md](RUNBOOK.md) | Step-by-step operation, Windows and Linux |
| [mediatypes.cfg](mediatypes.cfg) | What gets indexed (stages + extensions). Edit here, deploy to both machines |
| [indexer/diskindexer.cs](indexer/diskindexer.cs) | Windows indexer: compile with the in-box `csc.exe`, zero install |
| [puller/diskpuller.py](puller/diskpuller.py) | Linux puller + finalizer (Python 3.8+, standard library only) |

**Pipeline:** index each disk on Windows (metadata-only enumeration, hashing
only size-collision dedup candidates) -> pull unique files over read-only SMB
with inline verification -> extract metadata locally on Linux -> EXIF-date
folders + `index.db` + `duplicates.csv`.

**Status:** Python side tested end-to-end on synthetic data (T3-T6 in
DESIGN.md). C# side reviewed for C# 5 compatibility but not yet compile-tested:
run test T1 on the target Windows PC before first real use.
