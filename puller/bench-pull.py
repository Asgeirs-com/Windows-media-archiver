
#!/usr/bin/env python3
"""bench-pull.py - measure real pull throughput and estimate transfer time.

Copies a sample of real files from the mounted shares (SMB) to the archive
destination (exFAT), hashing while streaming - the same workload
diskpuller.py performs. Reports per-share and total MB/s, files/s, and an
ETA for a planned transfer volume.

--threads N runs N copy workers in parallel, to measure whether parallel
streams lift throughput on this rig (per-file SMB latency, antivirus
per-read scans and single-stream TCP windows all respond differently).
Compare --threads 1 vs 4 vs 8 before deciding anything.

Design notes (v3):
- NO up-front directory listing (v1 lesson: at archive scale, stat over SMB
  costs tens of minutes of silence). The sample streams lazily.
- No single file contributes more than --max-file-mb (default 256 MB).
- Every print is flushed and print-locked; safe to watch over ssh.
- --quiet suppresses per-file lines for threaded runs.

Safe: writes only into <dest>/bench-tmp/, unlinks each sample as it goes,
removes the folder afterwards. Read-only on the source, like the pull.

Usage:
  python3 puller/bench-pull.py --src-root /mnt/shares --dest /mnt/archive \
      [--sample-gb 2] [--total-gb 500] [--threads 1] [--quiet]
      [--share OldDiskD] [--max-file-mb 256]
"""
import argparse
import hashlib
import os
import queue
import random
import shutil
import sys
import threading
import time

STOP = object()


def main():
    ap = argparse.ArgumentParser(description="measure real pull throughput")
    ap.add_argument("--src-root", required=True, help="mounted shares, e.g. /mnt/shares")
    ap.add_argument("--dest", required=True, help="archive destination, e.g. /mnt/archive")
    ap.add_argument("--sample-gb", type=float, default=2.0, help="bytes to copy (default 2 GB)")
    ap.add_argument("--total-gb", type=float, default=0.0,
                    help="planned transfer volume for the ETA projection")
    ap.add_argument("--threads", type=int, default=1, help="parallel copy workers (default 1)")
    ap.add_argument("--quiet", action="store_true", help="no per-file lines, summary only")
    ap.add_argument("--share", default=None, help="restrict the sample to one share")
    ap.add_argument("--max-file-mb", type=int, default=256,
                    help="cap any single file's contribution (default 256 MB)")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    if args.threads < 1:
        print("ERROR: --threads must be >= 1")
        return 2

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
    q = queue.Queue(maxsize=max(4, args.threads * 4))
    counters = {"total": 0, "nfiles": 0, "idx": 0}
    per_share = {}
    clock_lock = threading.Lock()
    print_lock = threading.Lock()

    def out(msg):
        with print_lock:
            print(msg, flush=True)

    def copy_one(p):
        """Copy one file (capped), return (rel, share, got, dt, sz) or None."""
        with clock_lock:
            idx = counters["idx"]
            counters["idx"] += 1
        dst = os.path.join(tmp, "%06d" % idx)
        got = 0
        sz = 0
        s = time.perf_counter()
        try:
            with open(p, "rb") as fi, open(dst, "wb") as fo:
                sz = os.fstat(fi.fileno()).st_size
                if sz <= 0:
                    return None
                h = hashlib.sha256()
                while got < cap:
                    b = fi.read(min(1024 * 1024, cap - got))
                    if not b:
                        break
                    got += len(b)
                    h.update(b)
                    fo.write(b)
        except OSError:
            if os.path.exists(dst):
                os.unlink(dst)
            return None
        dt = time.perf_counter() - s
        if got <= 0:
            if os.path.exists(dst):
                os.unlink(dst)
            return None
        if os.path.exists(dst):
            os.unlink(dst)
        rel = os.path.relpath(p, args.src_root)
        return (rel, rel.split(os.sep)[0], got, dt, sz)

    def worker():
        while True:
            item = q.get()
            if item is STOP:
                return
            res = copy_one(item)
            if res is None:
                continue
            rel, share, got, dt, sz = res
            with clock_lock:
                counters["total"] += got
                counters["nfiles"] += 1
                d = per_share.setdefault(share, [0, 0.0])
                d[0] += got
                d[1] += dt
            if not args.quiet and dt > 0:
                out("  %7.1f MB/s  %8.2f MB  %s%s"
                    % (got / dt / 1048576.0, got / 1048576.0, rel,
                       " (first %d MB of %d)" % (args.max_file_mb, sz // 1048576)
                       if sz > cap else ""))

    threads = [threading.Thread(target=worker) for _ in range(args.threads)]
    for t in threads:
        t.start()

    print("Streaming sample from %s with %d worker(s) ..." % (root, args.threads), flush=True)
    t_all = time.perf_counter()
    for dp, dns, fns in os.walk(root):
        rng.shuffle(dns)
        if not fns:
            continue
        rng.shuffle(fns)
        for fn in fns:
            if counters["total"] >= target:
                break
            q.put(os.path.join(dp, fn))
        if counters["total"] >= target:
            break
    for _ in threads:
        q.put(STOP)
    for t in threads:
        t.join()
    wall = time.perf_counter() - t_all
    shutil.rmtree(tmp, ignore_errors=True)

    total = counters["total"]
    nfiles = counters["nfiles"]
    if nfiles == 0 or wall <= 0:
        print("ERROR: empty sample (no readable files under %s?)" % root)
        return 2

    rate = total / wall / 1048576.0
    print()
    print("Sample: %d files, %.2f GB in %.1f s at threads=%d (avg %.1f MB/file)"
          % (nfiles, total / 1073741824.0, wall, args.threads, total / nfiles / 1048576.0))
    print("Aggregate pull throughput: %.1f MB/s (%.1f files/s)"
          % (rate, nfiles / wall))
    for share in sorted(per_share):
        b, t = per_share[share]
        if t > 0:
            print("  %-20s %7.1f MB/s  (%.2f GB sampled)"
                  % (share, b / t / 1048576.0, b / 1073741824.0))
    if args.total_gb > 0:
        hours = args.total_gb * 1024.0 / (rate * 3600.0)
        print("Planned transfer of %.0f GB: ~%.1f hours at this rate%s"
              % (args.total_gb, hours,
                 " (per-share rates differ; slowest disk dominates if you pull one disk at a time)"
                 if len(per_share) > 1 else ""))
    print("(Sample deleted; source untouched.)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
