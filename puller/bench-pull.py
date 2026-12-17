
#!/usr/bin/env python3
"""bench-pull.py - measure real pull throughput and estimate transfer time.

Copies a sample of real files from the mounted shares (SMB) to the archive
destination (exFAT), hashing while streaming - the same workload
diskpuller.py performs. Reports per-share and total MB/s, files/s, and an
ETA for a planned transfer volume.

Deliberately NOT the same as resolve's stage A rate: fingerprinting is
seek-bound (one 16 KB read per file, ~20 ms/file on old disks); copying
streams whole files sequentially. Only this tool measures the real thing.

Design notes (v2, after a real-scale lesson):
- NO up-front directory listing. At archive scale os.walk + stat over SMB
  costs tens of minutes of silence. The sample streams lazily: directories
  are visited in shuffled order and files copied as encountered, so the
  first output appears within seconds.
- File sizes are taken (os.fstat) only for files actually copied.
- No single file contributes more than --max-file-mb (default 256 MB), so a
  4 GB video cannot stall the run; a partial sequential read measures the
  same streaming rate a full copy would.
- Every print is flushed; safe to watch over ssh.

Safe: writes only into <dest>/bench-tmp/, unlinks each sample as it goes,
removes the folder afterwards. Read-only on the source, like the pull.

Usage:
  python3 puller/bench-pull.py --src-root /mnt/shares --dest /mnt/archive \
      [--sample-gb 2] [--total-gb 500] [--share OldDiskD] [--max-file-mb 256]
"""
import argparse
import hashlib
import os
import random
import shutil
import sys
import time


def main():
    ap = argparse.ArgumentParser(description="measure real pull throughput")
    ap.add_argument("--src-root", required=True, help="mounted shares, e.g. /mnt/shares")
    ap.add_argument("--dest", required=True, help="archive destination, e.g. /mnt/archive")
    ap.add_argument("--sample-gb", type=float, default=2.0, help="bytes to copy (default 2 GB)")
    ap.add_argument("--total-gb", type=float, default=0.0,
                    help="planned transfer volume for the ETA projection")
    ap.add_argument("--share", default=None, help="restrict the sample to one share")
    ap.add_argument("--max-file-mb", type=int, default=256,
                    help="cap any single file's contribution (default 256 MB)")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    root = args.src_root
    if args.share:
        root = os.path.join(root, args.share)
    if not os.path.isdir(root):
        print("ERROR: %s is not a directory" % root)
        return 2

    target = int(args.sample_gb * 1024 ** 3)
    cap = args.max_file_mb * 1024 ** 2
    tmp = os.path.join(args.dest, "bench-tmp")
    os.makedirs(tmp, exist_ok=True)

    rng = random.Random(args.seed)
    total = 0
    nfiles = 0
    ndirs = 0
    per_share = {}
    t_all = time.perf_counter()
    print("Streaming sample from %s (first output within seconds) ..." % root, flush=True)
    for dp, dns, fns in os.walk(root):
        ndirs += 1
        rng.shuffle(dns)
        if not fns:
            continue
        rng.shuffle(fns)
        for fn in fns:
            if total >= target:
                break
            p = os.path.join(dp, fn)
            dst = os.path.join(tmp, "%06d" % nfiles)
            got = 0
            s = time.perf_counter()
            try:
                with open(p, "rb") as fi, open(dst, "wb") as fo:
                    sz = os.fstat(fi.fileno()).st_size
                    if sz <= 0:
                        continue
                    h = hashlib.sha256()
                    while got < cap:
                        b = fi.read(min(1024 * 1024, cap - got))
                        if not b:
                            break
                        got += len(b)
                        h.update(b)
                        fo.write(b)
            except OSError as e:
                if os.path.exists(dst):
                    os.unlink(dst)
                continue
            dt = time.perf_counter() - s
            if got <= 0:
                os.unlink(dst)
                continue
            rel = os.path.relpath(p, args.src_root)
            share = rel.split(os.sep)[0]
            d = per_share.setdefault(share, [0, 0.0])
            d[0] += got
            d[1] += dt
            total += got
            nfiles += 1
            os.unlink(dst)
            if dt > 0:
                print("  %7.1f MB/s  %8.2f MB  %s%s"
                      % (got / dt / 1048576.0, got / 1048576.0, rel,
                         " (first %d MB of %d)" % (args.max_file_mb, sz // 1048576)
                         if sz > cap else ""), flush=True)
        if total >= target:
            break
    wall = time.perf_counter() - t_all
    shutil.rmtree(tmp, ignore_errors=True)

    if nfiles == 0 or wall <= 0:
        print("ERROR: empty sample (no readable files under %s?)" % root)
        return 2

    rate = total / wall / 1048576.0
    print()
    print("Sample: %d files in %d dirs, %.2f GB in %.1f s (avg %.1f MB/file)"
          % (nfiles, ndirs, total / 1073741824.0, wall, total / nfiles / 1048576.0), flush=True)
    print("Aggregate pull throughput: %.1f MB/s (%.1f files/s)"
          % (rate, nfiles / wall), flush=True)
    for share in sorted(per_share):
        b, t = per_share[share]
        if t > 0:
            print("  %-20s %7.1f MB/s  (%.2f GB sampled)"
                  % (share, b / t / 1048576.0, b / 1073741824.0), flush=True)
    if args.total_gb > 0:
        hours = args.total_gb * 1024.0 / (rate * 3600.0)
        print("Planned transfer of %.0f GB: ~%.1f hours at this rate%s"
              % (args.total_gb, hours,
                 " (per-share rates differ; slowest disk dominates if you pull one disk at a time)"
                 if len(per_share) > 1 else ""), flush=True)
    print("(Sample deleted; source untouched.)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
