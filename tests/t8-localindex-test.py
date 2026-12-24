
#!/usr/bin/env python3
"""T8: localindex.py contract test (Linux, synthetic data, no real disks).

Verifies that merging a locally mounted disk (e.g. an old NTFS partition)
into an existing archive works end to end:
  phase 1: localindex produces standard manifests, drops files whose content
           is already archived, and reports them as duplicates
  phase 2: the puller pulls the manifests (share matching finds the local
           dir), dedups within the disk, and never re-copies archived content

Usage: python3 tests/t8-localindex-test.py   (from the repo root)
Expected result: T8 PASSED: 22 checks.
"""
import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LOCALINDEX = os.path.join(HERE, "..", "puller", "localindex.py")
PULLER = os.path.join(HERE, "..", "puller", "diskpuller.py")
ROOT = os.path.join(HERE, "t8-work")

passed = failed = 0


def check(cond, what):
    global passed, failed
    print("  %s  %s" % ("PASS" if cond else "FAIL", what))
    if cond:
        passed += 1
    else:
        failed += 1


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def main():
    shutil.rmtree(ROOT, ignore_errors=True)
    os.makedirs(ROOT)

    print("Setup: fake archive state + fake NTFS tree")
    cfg = os.path.join(ROOT, "mediatypes.cfg")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write("[photos]\ntool = exif\nextensions = jpg\n\n"
                "[clips]\ntool = video\nextensions = mov\n")
    c1, c2, c3, c4, c5 = (b"A" * 100, b"B" * 200, b"C" * 300, b"D" * 100, b"E" * 400)
    h1, h2, h4 = sha(c1), sha(c2), sha(c4)
    ntfs = os.path.join(ROOT, "ntfs")
    files = {
        "pics/a_copy.jpg": c1,          # already archived (state has h1)
        "pics/dup1.jpg": c2,            # NTFS-internal duplicate
        "pics/sub/dup2.jpg": c2,
        "pics/uniq.jpg": c3,            # unique size -> no hash, orphan
        "pics/samesize.jpg": c4,        # collides with archive size, different content
        "clips/vid.mov": c5,            # clips stage
        "notes.txt": b"not media",      # ignored per config
    }
    for rel, data in files.items():
        p = os.path.join(ntfs, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    # a full system disk's traps: dangling junction ("Users\All Users" style)
    # and a media-named file inside a system directory
    os.symlink("nonexistent-target", os.path.join(ntfs, "pics", "dangling.jpg"))
    wp = os.path.join(ntfs, "Windows", "System32")
    os.makedirs(wp, exist_ok=True)
    with open(os.path.join(wp, "wallpaper.jpg"), "wb") as f:
        f.write(c3)
    arch = os.path.join(ROOT, "archive")
    os.makedirs(arch)
    state = os.path.join(ROOT, "state.jsonl")
    with open(state, "w", encoding="utf-8") as f:
        f.write(json.dumps({"disk": "A-AAA11111", "src": "old\\a.jpg", "dst": "/x/a.jpg",
                            "sha256": h1, "size": len(c1), "mtime": "2020-01-01T00:00:00Z",
                            "stage": "photos", "ext": "jpg"}) + "\n")

    print("Phase 1: localindex")
    out = os.path.join(ROOT, "out")
    r = run([sys.executable, LOCALINDEX, "--root", ntfs, "--label", "N-TEST0001",
             "--out", out, "--state", state, "--cfg", cfg,
             "--duplicates", os.path.join(arch, "duplicates.csv"), "--threads", "2"])
    print(r.stderr.rstrip())
    check(r.returncode == 0, "localindex exit 0")
    mp = os.path.join(out, "manifest-N-TEST0001-photos.jsonl")
    mc = os.path.join(out, "manifest-N-TEST0001-clips.jsonl")
    check(os.path.exists(mp) and os.path.exists(mc), "per-stage manifests written")
    lines = open(mp, encoding="utf-8").read().splitlines()
    recs = [json.loads(l) for l in lines if "_meta" not in l]
    check(len(recs) == 4, "photos manifest has 4 records (a_copy dropped)")
    check(all("\\" in r["path"] for r in recs), "paths use Windows separators")
    byp = {r["path"]: r for r in recs}
    check(byp["pics\\uniq.jpg"]["fp"] is None, "unique-size file left as orphan (no hash)")
    check(byp["pics\\samesize.jpg"]["fp"] == "sha256:" + h4
          and byp["pics\\samesize.jpg"]["sha256"] == h4,
          "archive-size collider fully hashed")
    check(byp["pics\\dup1.jpg"]["fp"] == byp["pics\\sub\\dup2.jpg"]["fp"] == "sha256:" + h2,
          "NTFS-internal duplicates share a fingerprint")
    check(not any(r["path"].startswith("Windows") for r in recs),
          "system directories pruned")
    check(not any("dangling" in r["path"] for r in recs),
          "dangling junction/symlink skipped (no stat error)")
    check("links skipped" in r.stderr, "summary reports skipped links")
    dups = list(csv.reader(open(os.path.join(arch, "duplicates.csv"), encoding="utf-8")))
    check(len(dups) == 2 and dups[0][0] == "winner_disk", "duplicates.csv: header + archive-dup row")
    check(dups[1][1] == "old\\a.jpg" and dups[1][3] == "pics\\a_copy.jpg" and dups[1][6] == "yes",
          "archive-dup row maps NTFS file to its archived winner")

    print("Phase 1b: rerun localindex (must be idempotent)")
    r = run([sys.executable, LOCALINDEX, "--root", ntfs, "--label", "N-TEST0001",
             "--out", out, "--state", state, "--cfg", cfg,
             "--duplicates", os.path.join(arch, "duplicates.csv"), "--threads", "2"])
    check(r.returncode == 0, "localindex rerun exit 0")
    dups2 = list(csv.reader(open(os.path.join(arch, "duplicates.csv"), encoding="utf-8")))
    check(len(dups2) == 2, "rerun appends no duplicate rows (idempotent)")
    check(os.path.exists(os.path.join(out, "localindex-N-TEST0001.cache")),
          "hash cache written")
    check("4 reused from cache" in r.stderr,
          "rerun reuses all cached hashes (no re-read)")

    print("Phase 2: pull the NTFS manifests")
    r = run([sys.executable, PULLER, "pull",
             "--manifest", os.path.join(out, "manifest-*.jsonl"),
             "--src-root", ROOT, "--dest", arch, "--state", state,
             "--threads", "2", "--allow-unconfirmed", "--allow-unmounted-dest"])
    print(r.stderr.rstrip())
    check(r.returncode == 0, "pull exit 0 (share matching found the local dir)")
    check("copied 4" in r.stderr and "failed 0" in r.stderr,
          "4 winners copied (a_copy not among them)")
    got = {}
    for dirpath, _, fns in os.walk(arch):
        for fn in fns:
            got[fn] = open(os.path.join(dirpath, fn), "rb").read()
    check(len(got) == 5 and not any(k == "a_copy.jpg" for k in got),
          "archive: 4 new files, a_copy.jpg NOT re-copied")
    st = [json.loads(l) for l in open(state, encoding="utf-8") if l.strip()]
    check(len(st) == 5 and sum(1 for s in st if s["disk"] == "N-TEST0001") == 4,
          "state: 1 archived + 4 NTFS records appended")
    check(all(s["sha256"] == sha(d) for s in st if s["disk"] == "N-TEST0001"
              for d in [got[os.path.basename(s["dst"])] if os.path.basename(s["dst"]) in got else b""]),
          "every pulled sha256 matches the archived bytes")
    dups = list(csv.reader(open(os.path.join(arch, "duplicates.csv"), encoding="utf-8")))
    check(len(dups) == 3, "duplicates.csv: header + archive-dup + puller's dup row")

    print()
    if failed:
        print("T8 FAILED: %d checks failed." % failed)
        sys.exit(1)
    print("T8 PASSED: %d checks. localindex is ready for the real NTFS disk." % passed)
    sys.exit(0)


if __name__ == "__main__":
    main()
