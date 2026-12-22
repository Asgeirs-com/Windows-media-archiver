
#!/usr/bin/env python3
"""localindex.py - enumerate a locally mounted disk (e.g. an old NTFS
partition on the Linux box) into the standard manifest format diskpuller.py
understands, dedup-aware of what is already in the archive.

No Windows machine involved: mount the partition read-only and read it
directly. The tool reproduces the diskindexer contract (manifest-<label>-
<stage>.jsonl, backslash paths, _meta header) plus one thing the Windows flow
got from --resolve: every fingerprint is checked against the pull state, so a
file whose content is already archived is written to the duplicates report
instead of being pulled again.

Hashing strategy (deliberately simpler than the Windows three-tier dance):
a file whose size is unique across (this disk + the archive) cannot be a
duplicate of anything, so it gets no fingerprint - the puller archives it as
an orphan. Only size-colliders are hashed, with a full sha256: local disks
are fast, and full hashes make every such group content-confirmed, with
byte-for-byte verification at pull time.

Run it AFTER the pulls that fill --state (photos, then clips), so the archive
identity set is complete; NTFS media duplicating not-yet-pulled content would
otherwise slip through.

Usage:
  python3 localindex.py --root /mnt/ntfs --label M-1A2B3C4D \
      --out /srv/manifests-ntfs --state /srv/state/copied.jsonl \
      [--cfg mediatypes.cfg] [--duplicates /mnt/archive/duplicates.csv] \
      [--threads 2]

Then pull with the puller as usual, pointing --manifest at the new
manifests and --src-root at the PARENT of the mount (share matching probes
the parent and its immediate subdirectories):
  python3 diskpuller.py pull --manifest '/srv/manifests-ntfs/manifest-*.jsonl' \
      --src-root /mnt --dest /mnt/archive --state /srv/state/copied.jsonl ...
"""
import argparse
import csv
import hashlib
import json
import os
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

VERSION = "1.2"


def err(msg):
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()


def load_cfg(path):
    """Parse mediatypes.cfg: [(stage, [ext, ...]), ...]. First stage wins on
    duplicate extensions, exactly like the Windows indexer and puller."""
    stages = []
    if path and os.path.exists(path):
        cur = None
        for raw in open(path, encoding="utf-8"):
            line = raw.strip()
            if not line or line[0] in ";#":
                continue
            if line.startswith("[") and line.endswith("]"):
                cur = line[1:-1].strip().lower()
                stages.append((cur, []))
            elif "=" in line and cur is not None:
                k, v = line.split("=", 1)
                if k.strip().lower() == "extensions":
                    stages[-1][1].extend(e.lower() for e in v.split())
        if stages:
            err("config: stages %s" % ", ".join(s for s, _ in stages))
            return stages
    err("WARN: config '%s' not found or empty; assuming default stages (photos/clips)." % path)
    return [("photos", "jpg jpeg jpe heic heif cr2 crw nef nrw arw dng orf rw2 raf sr2 srf pef 3fr x3f mrw erf dcr kdc r3d fff iiq tif tiff".split()),
            ("clips", "mov avi mp4 m4v mpg mpeg mts m2ts 3gp wmv dv mod tod".split())]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fmt_mtime(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main():
    ap = argparse.ArgumentParser(description="enumerate a local disk into standard manifests")
    ap.add_argument("--root", required=True, help="mount point of the disk, e.g. /mnt/ntfs")
    ap.add_argument("--label", required=True, help="disk label, e.g. M-1A2B3C4D")
    ap.add_argument("--out", required=True, help="directory for the manifest files")
    ap.add_argument("--state", required=True, help="pull state file (archive identity)")
    ap.add_argument("--cfg", default="mediatypes.cfg")
    ap.add_argument("--duplicates", default=None,
                    help="append archive-duplicate rows to this CSV (e.g. /mnt/archive/duplicates.csv)")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--cache", default=None,
                    help="hash cache (path<TAB>size<TAB>mtime<TAB>sha); default <out>/localindex-<label>.cache")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        err("ERROR: --root %s is not a directory" % root)
        sys.exit(2)
    if not os.path.exists(args.out):
        os.makedirs(args.out, exist_ok=True)

    stages = load_cfg(args.cfg)
    ext_stage = {}
    for name, exts in stages:
        for e in exts:
            ext_stage.setdefault(e, name)          # first stage wins

    # ---- 1. enumerate -------------------------------------------------------
    # Full Windows SYSTEM disks arrive here too: junctions ("Users\All Users"
    # -> C:\ProgramData) are dangling symlinks on Linux, and system folders
    # hold no family media. So: check the extension BEFORE touching the
    # filesystem (a non-media file costs nothing), prune system directories,
    # and skip links cleanly via lstat.
    SYSTEM_DIRS = {"windows", "program files", "program files (x86)",
                   "programdata", "$recycle.bin", "system volume information",
                   "appdata", "msocache", "perflogs", "config.msi"}
    err("localindex %s: enumerating %s ..." % (VERSION, root))
    recs = []          # manifest records
    abs_of = {}        # id(rec) -> absolute path
    stat_errs = 0
    skipped_links = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in sorted(dirnames) if d.lower() not in SYSTEM_DIRS]
        for fn in sorted(filenames):
            ext = os.path.splitext(fn)[1][1:].lower()
            stage = ext_stage.get(ext)
            if stage is None:
                continue                             # not media, per config: no stat
            p = os.path.join(dirpath, fn)
            rel = os.path.relpath(p, root).replace(os.sep, "\\")
            try:
                st = os.lstat(p)
            except OSError as e:
                stat_errs += 1
                err("  stat failed: %s (%s)" % (rel, e))
                continue
            if os.path.islink(p):                    # junction/reparse point
                skipped_links += 1
                continue
            r = {"stage": stage, "path": rel, "ext": ext,
                 "size": st.st_size, "mtime": fmt_mtime(st.st_mtime),
                 "fp": None, "sha256": None, "err": None}
            recs.append(r)
            abs_of[id(r)] = p
    err("  %d media files (%d stat errors, %d links skipped)" %
        (len(recs), stat_errs, skipped_links))
    if not recs:
        err("no media files found; nothing to do")
        sys.exit(0)

    # ---- 2. archive identity from the pull state ----------------------------
    arch_shas = {}     # sha -> (disk, src) of the archived copy
    arch_sizes = set()
    if os.path.exists(args.state):
        with open(args.state, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue                         # torn tail after a crash
                if r.get("sha256"):
                    arch_shas.setdefault(r["sha256"], (r.get("disk", ""), r.get("src", "")))
                if isinstance(r.get("size"), int):
                    arch_sizes.add(r["size"])
    err("archive state: %d unique content hashes, %d distinct sizes" % (len(arch_shas), len(arch_sizes)))

    # ---- 3. hash the size-colliders (resumable via the cache) ----------------
    cnt = Counter(r["size"] for r in recs)
    todo = [r for r in recs if cnt[r["size"]] > 1 or r["size"] in arch_sizes]
    cache_path = args.cache or os.path.join(args.out, "localindex-%s.cache" % args.label)
    cache = {}
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) == 4:
                    cache[parts[0]] = (parts[1], parts[2], parts[3])
    fresh = []
    reused = 0
    for r in todo:
        c = cache.get(r["path"])
        if c and c[0] == str(r["size"]) and c[1] == r["mtime"]:
            r["sha256"] = c[2]
            r["fp"] = "sha256:" + c[2]
            reused += 1
        else:
            fresh.append(r)
    err("hashing %d size-colliders: %d reused from cache, %d to read (%.1f GB), %d threads ..." %
        (len(todo), reused, len(fresh), sum(r["size"] for r in fresh) / 1e9, max(1, args.threads)))
    todo = fresh
    results = []
    done = [0]
    t0 = time.time()
    lock = threading.Lock()

    def hash_one(r):
        try:
            h = sha256_file(abs_of[id(r)])
        except OSError as e:
            return (r, None, str(e))
        with lock:
            done[0] += 1
            if done[0] % 500 == 0 or done[0] == len(todo):
                rate = done[0] / max(time.time() - t0, 0.001)
                eta = (len(todo) - done[0]) / max(rate, 0.001)
                err("  hashed %d/%d (%.0f files/s, ETA %dm%02ds)" %
                    (done[0], len(todo), rate, eta // 60, eta % 60))
        return (r, h, None)

    hash_errs = 0
    cache_f = open(cache_path, "a", encoding="utf-8")   # incremental: Ctrl+C-safe
    pending_cache = [0]
    def cache_add(r, h):
        cache_f.write("%s\t%d\t%s\t%s\n" % (r["path"], r["size"], r["mtime"], h))
        pending_cache[0] += 1
        if pending_cache[0] % 200 == 0:
            cache_f.flush()
    with ThreadPoolExecutor(max_workers=max(1, args.threads)) as ex:
        for r, h, e in ex.map(hash_one, todo):
            results.append((r, h, e))
            if h is not None:
                cache_add(r, h)
            if h is None:
                r["err"] = "hash: " + e
                hash_errs += 1
                continue
            r["sha256"] = h
            r["fp"] = "sha256:" + h

    # the cache was flushed incrementally during hashing (every 200 entries):
    # a Ctrl+C mid-hash loses at most the entries still in the buffer
    cache_f.flush()
    cache_f.close()
    err("hash cache updated: %s" % cache_path)

    # ---- 4. split: archive duplicates vs. manifest records -------------------
    arch_dups = []
    kept = []
    for r in sorted(recs, key=lambda x: x["path"]):
        if r["sha256"] and r["sha256"] in arch_shas:
            wd, ws = arch_shas[r["sha256"]]
            same = os.path.basename(r["path"]).lower() == \
                os.path.basename(str(ws).replace("\\", os.sep)).lower()
            arch_dups.append([wd, ws, args.label, r["path"], r["size"],
                              r["sha256"], "yes", "yes" if same else ""])
        else:
            kept.append(r)
    dup_bytes = sum(int(row[4]) for row in arch_dups)
    err("archive duplicates: %d files, %.1f GB already archived (not pulled again)" %
        (len(arch_dups), dup_bytes / 1e9))
    if hash_errs:
        err("WARN: %d files could not be hashed (kept with err; the pull will retry and record failures)" % hash_errs)

    # ---- 5. write manifests ---------------------------------------------------
    by_stage = {}
    for r in kept:
        by_stage.setdefault(r["stage"], []).append(r)
    for stage in sorted(by_stage):
        path = os.path.join(args.out, "manifest-%s-%s.jsonl" % (args.label, stage))
        with open(path, "w", encoding="utf-8") as f:
            meta = {"_meta": 1, "disk": args.label, "drive": "local", "root": root,
                    "stage": stage, "scanned": "t", "resolved": "t"}
            f.write(json.dumps(meta) + "\n")
            for r in by_stage[stage]:
                f.write(json.dumps(r) + "\n")
        err("wrote %s: %d records" % (path, len(by_stage[stage])))

    # ---- 6. duplicates report (same 8-column format the puller writes) ------
    if arch_dups:
        dup_csv = args.duplicates or os.path.join(args.out, "archive-duplicates.csv")
        reported = set()
        if os.path.exists(dup_csv):
            with open(dup_csv, newline="", encoding="utf-8") as cf:
                for row in csv.reader(cf):
                    if len(row) >= 4:
                        reported.add((row[2], row[3]))    # (dup_disk, dup_src)
        fresh = [row for row in arch_dups if (row[2], row[3]) not in reported]
        write_header = not os.path.exists(dup_csv) or os.path.getsize(dup_csv) == 0
        if fresh:
            with open(dup_csv, "a", newline="", encoding="utf-8") as cf:
                w = csv.writer(cf)
                if write_header:
                    w.writerow(["winner_disk", "winner_src", "dup_disk", "dup_src",
                                "size", "sha256", "confirmed", "same_name"])
                w.writerows(fresh)
        err("appended %d archive-duplicate rows to %s (%d already reported, rerun-safe)" %
            (len(fresh), dup_csv, len(arch_dups) - len(fresh)))

    err("localindex done: %d kept, %d archive duplicates, %d hash errors, %d stat errors" %
        (len(kept), len(arch_dups), hash_errs, stat_errs))
    sys.exit(0)


if __name__ == "__main__":
    main()
