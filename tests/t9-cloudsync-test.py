
#!/usr/bin/env python3
"""T9: cloudsync.py contract test (Linux, synthetic data, stub rclone).

Verifies the cloud-upload preparation flow:
  - the remote MD5 listing is parsed (a stub rclone prints a canned listing)
  - content already in the cloud is skipped, whatever its remote path
  - duplicates across sources (archive wins) and within a source are skipped
  - upload lists are exact, rclone commands are printed with --files-from
  - the MD5 cache makes reruns cost nothing

Usage: python3 tests/t9-cloudsync-test.py   (from the repo root)
Expected result: T9 PASSED: 20 checks.
"""
import shlex
import hashlib
import os
import shutil
import stat
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CLOUDSYNC = os.path.join(HERE, "..", "puller", "cloudsync.py")
ROOT = os.path.join(HERE, "t9-work")

passed = failed = 0


def check(cond, what):
    global passed, failed
    print("  %s  %s" % ("PASS" if cond else "FAIL", what))
    if cond:
        passed += 1
    else:
        failed += 1


def md5(data):
    return hashlib.md5(data).hexdigest()


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def main():
    shutil.rmtree(ROOT, ignore_errors=True)
    os.makedirs(ROOT)

    print("Setup: stub rclone + two sources")
    c1, c2, c3, c4 = (b"R" * 100, b"K" * 200, b"D" * 300, b"N" * 400)
    cfg = os.path.join(ROOT, "mediatypes.cfg")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write("[photos]\ntool = exif\nextensions = jpg\n")
    arch = os.path.join(ROOT, "archive dir")     # space: RUN lines must be quoted
    raw = os.path.join(ROOT, "raw dir")
    for sub, data in (("pics/keep1.jpg", c2), ("pics/already.jpg", c1),
                      ("pics/aa.jpg", c3), ("pics/bb.jpg", c3)):
        p = os.path.join(arch, *sub.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    for sub, data in (("sub/keep2.jpg", c4), ("sub/aa_copy.jpg", c3),
                      ("notes.txt", b"not media")):
        p = os.path.join(raw, *sub.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    # stub rclone: answers 'lsf' with a listing whose first file (old path)
    # has the MD5 of c1 - i.e. the cloud already holds already.jpg's content
    stub = os.path.join(ROOT, "fake-rclone.sh")
    with open(stub, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\n[ "$1" = "lsf" ] && printf "%s;old/IMG_0001.jpg\\n" "%s" && exit 0\nexit 1\n' % (md5(c1), md5(c1)))
    os.chmod(stub, os.stat(stub).st_mode | stat.S_IEXEC)

    out = os.path.join(ROOT, "out")
    print("Phase 1: cloudsync")
    r = run([sys.executable, CLOUDSYNC,
             "--remote", "jotta:MediaArchive",
             "--source", arch,
             "--source", raw + ":inbox/M-TEST0001",
             "--out", out, "--cfg", cfg, "--rclone", stub, "--threads", "2"])
    print(r.stderr.rstrip())
    check(r.returncode == 0, "cloudsync exit 0")
    up0 = open(os.path.join(out, "upload-0.txt"), encoding="utf-8").read().split()
    up1 = open(os.path.join(out, "upload-1.txt"), encoding="utf-8").read().split()
    check(up0 == ["pics/aa.jpg", "pics/keep1.jpg"],
          "upload-0 exact (remote-dupe and bb.jpg excluded)")
    check(up1 == ["sub/keep2.jpg"],
          "upload-1 exact (cross-source dupe excluded)")
    rem = list(__import__("csv").reader(open(os.path.join(out, "already-in-cloud.csv"), encoding="utf-8")))
    check(len(rem) == 2 and rem[1][2] == "old/IMG_0001.jpg",
          "already-in-cloud.csv maps local file to its remote path")
    dup = list(__import__("csv").reader(open(os.path.join(out, "local-duplicates.csv"), encoding="utf-8")))
    check(len(dup) == 3 and dup[1][1].endswith("aa.jpg") and dup[2][1].endswith("aa.jpg"),
          "local-duplicates.csv: within-source and cross-source rows")
    check("RUN: rclone copy" in r.stderr and "--files-from" in r.stderr
          and "--checksum" in r.stderr,
          "rclone commands printed with --files-from and --checksum")
    check("jotta:MediaArchive/inbox/M-TEST0001" in r.stderr,
          "second source gets its remote subpath")
    run_lines = [l[5:] for l in r.stderr.splitlines() if l.startswith("RUN: ")]
    check(len(run_lines) == 2 and
          all(shlex.split(l)[2] == d for l, d in
              zip(run_lines, (arch, raw))),
          "RUN lines survive shell parsing (paths with spaces stay quoted)")
    check("remote: 1 files with MD5" in r.stderr, "remote listing parsed")
    check("3 to upload, 1 already in the cloud (skipped), 2 local duplicates (skipped)" in r.stderr,
          "summary counts")
    cache = os.path.join(out, "md5.cache")
    check(os.path.exists(cache) and len(open(cache, encoding="utf-8").read().splitlines()) == 6,
          "md5 cache written (6 entries)")
    check(not any("notes.txt" in l for l in r.stderr), "non-media ignored")

    print("Phase 2: fresh remote (no folder yet)")
    stub2 = os.path.join(ROOT, "fresh-rclone.sh")
    with open(stub2, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\necho "Failed to lsf: error in ListJSON: directory not found" >&2\nexit 1\n')
    os.chmod(stub2, os.stat(stub2).st_mode | stat.S_IEXEC)
    out2 = os.path.join(ROOT, "out2")
    r = run([sys.executable, CLOUDSYNC,
             "--remote", "jotta:MediaArchive",
             "--source", arch,
             "--out", out2, "--cfg", cfg, "--rclone", stub2, "--threads", "2"])
    check(r.returncode == 0 and "starting fresh" in r.stderr,
          "missing remote folder treated as fresh start (exit 0)")
    check(open(os.path.join(out2, "upload-0.txt"), encoding="utf-8").read().split() ==
          ["pics/aa.jpg", "pics/already.jpg", "pics/keep1.jpg"],
          "fresh-remote upload list has everything (only bb.jpg deduped)")

    print("Phase 3: account-wide dedup (--dedup-remote)")
    c5 = b"R" * 77
    with open(os.path.join(arch, "pics", "c5.jpg"), "wb") as f:
        f.write(c5)
    m1, m5 = md5(c1), md5(c5)
    stub3 = os.path.join(ROOT, "dedup-rclone.sh")
    with open(stub3, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\n'
                'case "$*" in\n'
                '  *MediaArchive*) printf "' + m1 + ';old/IMG_0001.jpg\\n"; exit 0;;\n'
                '  *) printf "' + m1 + ';old/IMG_0001.jpg\\n' + m5 + ';old/summer2.jpg\\n"; exit 0;;\n'
                'esac\n'
                'exit 1\n')
    os.chmod(stub3, os.stat(stub3).st_mode | stat.S_IEXEC)
    out3 = os.path.join(ROOT, "out3")
    r = run([sys.executable, CLOUDSYNC,
             "--remote", "jotta:MediaArchive",
             "--dedup-remote", "jotta:",
             "--source", arch,
             "--out", out3, "--cfg", cfg, "--rclone", stub3, "--threads", "2"])
    check(r.returncode == 0 and "listing jotta: ..." in r.stderr and "remote: 2 files with MD5" in r.stderr,
          "listing follows --dedup-remote (account root), not the destination")
    check(open(os.path.join(out3, "upload-0.txt"), encoding="utf-8").read().split() ==
          ["pics/aa.jpg", "pics/keep1.jpg"],
          "c5.jpg skipped: already in the account under an old path")
    rem3 = list(__import__("csv").reader(open(os.path.join(out3, "already-in-cloud.csv"), encoding="utf-8")))
    check(len(rem3) >= 2 and any(row[2] == "old/summer2.jpg" for row in rem3),
          "already-in-cloud.csv points to the OLD remote path for c5")
    check("jotta:MediaArchive/inbox" not in r.stderr and
          "rclone copy %s jotta:MediaArchive" % shlex.quote(arch) in r.stderr,
          "upload destination stays --remote (MediaArchive), not the dedup root")
    os.unlink(os.path.join(arch, "pics", "c5.jpg"))   # restore the fixture for phase 4

    print("Phase 4: rerun (cache)")
    r = run([sys.executable, CLOUDSYNC,
             "--remote", "jotta:MediaArchive",
             "--source", arch,
             "--source", raw + ":inbox/M-TEST0001",
             "--out", out, "--cfg", cfg, "--rclone", stub, "--threads", "2"])
    check(r.returncode == 0 and "6 reused from cache" in r.stderr,
          "rerun reuses every cached MD5 (no re-read)")
    up0b = open(os.path.join(out, "upload-0.txt"), encoding="utf-8").read().split()
    check(up0b == up0, "rerun upload list identical (deterministic)")

    print()
    if failed:
        print("T9 FAILED: %d checks failed." % failed)
        sys.exit(1)
    print("T9 PASSED: %d checks. cloudsync is ready for the real remote." % passed)
    sys.exit(0)


if __name__ == "__main__":
    main()
