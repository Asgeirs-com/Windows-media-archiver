
#!/usr/bin/env python3
"""bench-pull.py - measure real pull throughput and estimate transfer time.

Copies a random sample of real files from the mounted shares (SMB) to the
archive destination (exFAT), hashing while streaming - byte for byte the
same workload diskpuller.py performs. Reports per-share and total MB/s,
files/s, and an ETA for a planned transfer volume.

Deliberately NOT the same as resolve's stage A rate: fingerprinting is
seek-bound (one 16 KB read per file, ~20 ms/file on old disks); copying
streams whole files sequentially. Only this tool measures the real thing.

Safe: writes only into <dest>/bench-tmp/, removes it afterwards. Read-only
on the source, like the pull itself.

Usage:
  python3 puller/bench-pull.py --src-root /mnt/shares --dest /mnt/archive \
      [--sample-gb 2] [--total-gb 500] [--share OldDiskD] [--seed 7]
"""
import argparse
import hashlib
import os
import random
import shutil
import sys
import time


def walk_files(root):
    for dp, dns, fns in os.walk(root):
        dns.sort()
        for fn in sorted(fns):
            p = os.path.join(dp, fn)
            try:
                sz = os.path.getsize(p)
            except OSError:
                continue
            if sz > 0:
                yield p, sz


def main():
    ap = argparse.ArgumentParser(description="measure real pull throughput")
    ap.add_argument("--src-root", required=True, help="mounted shares, e.g. /mnt/shares")
    ap.add_argument("--dest", required=True, help="archive destination, e.g. /mnt/archive")
    ap.add_argument("--sample-gb", type=float, default=2.0, help="bytes to copy (default 2 GB)")
    ap.add_argument("--total-gb", type=float, default=0.0,
                    help="planned transfer volume for the ETA projection")
    ap.add_argument("--share", default=None, help="restrict the sample to one share")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    root = args.src_root
    if args.share:
        root = os.path.join(root, args.share)
    if not os.path.isdir(root):
        print("ERROR: %s is not a directory" % root)
        return 2

    sample_bytes = int(args.sample_gb * 1024 ** 3)
    print("Sampling files under %s ..." % root)
    files = list(walk_files(root))
    if not files:
        print("ERROR: no files found under %s" % root)
        return 2
    rng = random.Random(args.seed)
    rng.shuffle(files)

    tmp = os.path.join(args.dest, "bench-tmp")
    os.makedirs(tmp, exist_ok=True)

    total = 0
    nfiles = 0
    per_share = {}
    t_all = time.perf_counter()
    for p, sz in files:
        if total >= sample_bytes:
            break
        rel = os.path.relpath(p, args.src_root)
        share = rel.split(os.sep)[0]
        dst = os.path.join(tmp, "%06d" % nfiles)
        h = hashlib.sha256()
        got = 0
        s = time.perf_counter()
        with open(p, "rb") as fi, open(dst, "wb") as fo:
            while True:
                b = fi.read(1024 * 1024)
                if not b:
                    break
                got += len(b)
                h.update(b)
                fo.write(b)
        dt = time.perf_counter() - s
        d = per_share.setdefault(share, [0, 0.0])
        d[0] += got
        d[1] += dt
        total += got
        nfiles += 1
        if dt > 0:
            print("  %7.1f MB/s  %8.2f MB  %s" % (got / dt / 1048576.0, got / 1048576.0, rel))
        if total < sample_bytes:
            os.unlink(dst)
    wall = time.perf_counter() - t_all
    shutil.rmtree(tmp, ignore_errors=True)

    if nfiles == 0 or wall <= 0:
        print("ERROR: empty sample")
        return 2

    rate = total / wall / 1048576.0
    print()
    print("Sample: %d files, %.2f GB in %.1f s (avg %.1f MB/file)"
          % (nfiles, total / 1073741824.0, wall, total / nfiles / 1048576.0))
    print("Aggregate pull throughput: %.1f MB/s (%.1f files/s)"
          % (rate, nfiles / wall))
    for share in sorted(per_share):
        b, t = per_share[share]
        if t > 0:
            print("  %-20s %7.1f MB/s  (%.2f GB sampled)" % (share, b / t / 1048576.0, b / 1073741824.0))
    if args.total_gb > 0:
        hours = args.total_gb * 1024.0 / (rate * 3600.0)
        print("Planned transfer of %.0f GB: ~%.1f hours at this rate%s"
              % (args.total_gb, hours,
                 " (per-share rates differ; slowest disk dominates if you pull one disk at a time)" if len(per_share) > 1 else ""))
    print("(Sample deleted from %s; source untouched.)" % tmp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
