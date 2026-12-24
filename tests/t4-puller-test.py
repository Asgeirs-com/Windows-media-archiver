
#!/usr/bin/env python3
"""t4-puller-test.py - end-to-end synthetic test for diskpuller.py on Linux.

Builds a fake two-disk share tree plus manifests in the EXACT format
diskindexer.exe --resolve emits (fp fingerprints, confirmed sha256), then:

  1. pull            -> cross-disk dedup, inline hash verification, .part safety
  2. pull again      -> resume: nothing copied, all skipped
  3. strict gate     -> unconfirmed probable duplicate: must REFUSE (exit 1)
  4. --allow-unconfirmed -> proceeds, group marked fp-only
  5. finalize        -> SQLite index; every stored hash independently re-verified

Everything happens in a temp directory: no real shares, manifests or archives
are touched. Safe to run at any time, even mid-resolve.

Usage:   python3 tests/t4-puller-test.py [--puller PATH] [--keep]
Exit:    0 all checks passed, 1 otherwise.
"""
import argparse
import csv
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

EMPTY_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
PASSED = 0
FAILED = 0


def check(ok, name):
    global PASSED, FAILED
    if ok:
        print("  PASS  " + name)
        PASSED += 1
    else:
        print("  FAIL  " + name)
        FAILED += 1


def sha(b):
    return hashlib.sha256(b).hexdigest()


def p64(b):
    return "p64:" + sha(b[:65536] + b[-65536:])


def wf(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def meta(label, drive, stage):
    return {"_meta": 1, "disk": label, "drive": drive, "root": drive + "\\",
            "stage": stage, "scanned": "2026-12-17T00:00:00Z",
            "resolved": "2026-12-17T01:00:00Z"}


def rec(stage, path, size, fp, s256):
    return {"stage": stage, "path": path, "ext": path.split(".")[-1].lower(),
            "size": size, "mtime": "2011-07-15T10:00:00Z",
            "fp": fp, "sha256": s256, "err": None}


def write_manifest(dirpath, label, stage, records):
    os.makedirs(dirpath, exist_ok=True)
    p = os.path.join(dirpath, "manifest-%s-%s.jsonl" % (label, stage))
    with open(p, "w", encoding="utf-8") as f:
        f.write(json.dumps(meta(label, "X:", stage), ensure_ascii=False) + "\n")
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return p


def run_pull(puller, manifests, src, dest, state, extra=()):
    return subprocess.run(
        [sys.executable, puller, "pull", "--manifest", manifests,
         "--src-root", src, "--dest", dest, "--state", state,
         "--allow-unmounted-dest"] + list(extra),
        capture_output=True, text=True)


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser()
    ap.add_argument("--puller",
                    default=os.path.join(here, "..", "puller", "diskpuller.py"),
                    help="path to diskpuller.py")
    ap.add_argument("--keep", action="store_true", help="keep the temp dir")
    args = ap.parse_args()
    puller = os.path.abspath(args.puller)
    if not os.path.exists(puller):
        print("ERROR: puller not found at %s" % puller)
        return 2

    root = tempfile.mkdtemp(prefix="wma-t4-")
    shares = os.path.join(root, "shares")
    mans = os.path.join(root, "manifests")
    archive = os.path.join(root, "archive")
    state = os.path.join(root, "state", "copied.jsonl")
    db = os.path.join(root, "index.db")
    A, B = "X-TESTAAAA", "X-TESTBBBB"

    print("1. Building fake shares and manifests in %s" % root)
    X = b"FAKE-JPG-BYTES 0123456789 ABCDEFGHIJ"          # 36 B trio
    Y = b"UNIQUE-PHOTO-DIFFERENT-LENGTH"                  # 29 B unique
    Z = bytes(bytearray(range(256))) * 1200               # 307200 B big dup
    W = b"FAKE-MOV"                                       # 8 B unique clip
    V = b"OTHER-PHOTO-SAME-NAME-DIFFERENT-BYTES"          # 35 B unique, same NAME as Y
    shaX, shaY, shaZ, shaW = sha(X), sha(Y), sha(Z), sha(W)

    wf(os.path.join(shares, "diskA", "pics", "IMG_001.jpg"), X)
    wf(os.path.join(shares, "diskA", "backup", "IMG_001_copy.jpg"), X)
    wf(os.path.join(shares, "diskA", "pics", "bild \u00e6\u00f8\u00e5.jpg"), X)
    wf(os.path.join(shares, "diskA", "pics", "unique.jpg"), Y)
    wf(os.path.join(shares, "diskA", "pics", "empty.jpg"), b"")
    wf(os.path.join(shares, "diskA", "big", "big1.jpg"), Z)
    wf(os.path.join(shares, "diskB", "pics", "empty2.jpg"), b"")
    wf(os.path.join(shares, "diskB", "backup", "big1.jpg"), Z)
    wf(os.path.join(shares, "diskB", "other", "clip.mov"), W)
    wf(os.path.join(shares, "diskB", "pics", "unique.jpg"), V)

    a_photos = [
        rec("photos", "pics\\IMG_001.jpg", len(X), "sha256:" + shaX, shaX),
        rec("photos", "backup\\IMG_001_copy.jpg", len(X), "sha256:" + shaX, shaX),
        rec("photos", "pics\\bild \u00e6\u00f8\u00e5.jpg", len(X), "sha256:" + shaX, shaX),
        rec("photos", "pics\\unique.jpg", len(Y), None, None),
        rec("photos", "pics\\empty.jpg", 0, "sha256:" + EMPTY_SHA, EMPTY_SHA),
        rec("photos", "big\\big1.jpg", len(Z), p64(Z), shaZ),
    ]
    b_photos = [
        rec("photos", "pics\\unique.jpg", len(V), None, None),
        rec("photos", "pics\\empty2.jpg", 0, "sha256:" + EMPTY_SHA, EMPTY_SHA),
        rec("photos", "backup\\big1.jpg", len(Z), p64(Z), shaZ),
    ]
    b_clips = [
        rec("clips", "other\\clip.mov", len(W), None, None),
    ]
    write_manifest(mans, A, "photos", a_photos)
    write_manifest(mans, B, "photos", b_photos)
    write_manifest(mans, B, "clips", b_clips)

    print("2. Pull (fresh)")
    r = run_pull(puller, os.path.join(mans, "manifest-*.jsonl"),
                 shares, archive, state)
    check(r.returncode == 0, "pull exit 0 (stderr: %s)" % r.stderr.strip()[:120])
    check("copied 6" in r.stderr, "6 winners copied (trio dedup + cross-disk big + empty pair + same-name pair)")

    got = sorted(os.path.relpath(os.path.join(dp, f), archive)
                 for dp, _, fs in os.walk(archive) for f in fs
                 if not f.startswith("pull-errors") and f != "duplicates.csv")
    want = sorted([
        "photos/2011/2011-07/IMG_001.jpg",
        "photos/2011/2011-07/unique.jpg",
        "photos/2011/2011-07/unique~2.jpg",
        "photos/2011/2011-07/empty.jpg",
        "photos/2011/2011-07/big1.jpg",
        "clips/2011/2011-07/clip.mov",
    ])
    check(got == want, "archive tree exactly the 5 winners (got %s)" % got)

    dup_rows = read_csv(os.path.join(archive, "duplicates.csv"))
    check(dup_rows[0] == ["winner_disk", "winner_src", "dup_disk", "dup_src",
                          "size", "sha256", "confirmed", "same_name"],
          "duplicates.csv has the 8-column header")
    check(len(dup_rows) - 1 == 4, "4 duplicate records (2 trio losers, big pair, empty2)")
    check(all(row[6] == "yes" for row in dup_rows[1:]), "all groups confirmed")
    renamed = [row for row in dup_rows[1:] if row[3].endswith("IMG_001_copy.jpg")]
    check(renamed and renamed[0][7] == "", "same_name empty for the renamed copy")
    samename = [row for row in dup_rows[1:] if row[3].endswith("big1.jpg")]
    check(samename and samename[0][7] == "yes", "same_name=yes for the identical-name cross-disk pair")

    st = [json.loads(l) for l in open(state, encoding="utf-8") if l.strip()]
    check(len(st) == 6, "state file has 6 records")
    bad = [s for s in st if sha(open(s["dst"], "rb").read()) != s["sha256"]]
    check(not bad, "every state sha256 independently matches the copied bytes")
    check(any(s["fp"] and s["fp"].startswith("p64:") for s in st),
          "state records carry the fingerprint (p64 present)")

    print("3. Pull (resume)")
    r2 = run_pull(puller, os.path.join(mans, "manifest-*.jsonl"),
                  shares, archive, state)
    check(r2.returncode == 0, "resume pull exit 0")
    check("copied 0" in r2.stderr, "resume copied 0 (all skipped)")

    print("3b. Pull (parallel, 3 threads)")
    archive3 = os.path.join(root, "archive3")
    state3 = os.path.join(root, "state3", "copied.jsonl")
    rT = run_pull(puller, os.path.join(mans, "manifest-*.jsonl"),
                  shares, archive3, state3, extra=["--threads", "3"])
    check(rT.returncode == 0, "threaded pull exit 0")
    check("copied 6" in rT.stderr, "threaded pull copied the same 6 winners")
    got3 = sorted(os.path.relpath(os.path.join(dp, f), archive3)
                  for dp, _, fs in os.walk(archive3) for f in fs
                  if not f.startswith("pull-errors") and f != "duplicates.csv")
    check(got3 == want, "threaded archive tree identical to sequential")
    st3 = [json.loads(l) for l in open(state3, encoding="utf-8") if l.strip()]
    check(len(st3) == 6, "threaded state has 6 records")
    bad3 = [q for q in st3 if sha(open(q["dst"], "rb").read()) != q["sha256"]]
    check(not bad3, "threaded: every state sha256 matches copied bytes")
    parts = [f for dp, _, fs in os.walk(archive3) for f in fs if f.endswith(".part")]
    check(not parts, "threaded: no .part files left behind")

    print("3c. Pull (--prefer-disk: read cross-disk winners from the preferred disk)")
    archive4 = os.path.join(root, "archive4")
    state4 = os.path.join(root, "state4", "copied.jsonl")
    rP = run_pull(puller, os.path.join(mans, "manifest-*.jsonl"),
                  shares, archive4, state4, extra=["--prefer-disk", B])
    check(rP.returncode == 0, "prefer-disk pull exit 0")
    check("copied 6" in rP.stderr, "prefer-disk pull copied the same 6 winners")
    st4 = [json.loads(l) for l in open(state4, encoding="utf-8") if l.strip()]
    alts = [q for q in st4 if q.get("alt_disk") == B]
    check(len(alts) == 2, "both cross-disk winners read from the preferred disk")
    check({q["src"] for q in alts} == {"big\\big1.jpg", "pics\\empty.jpg"},
          "state keeps the winner's provenance (src/disk), alt in alt_src")
    bad4 = [q for q in st4 if sha(open(q["dst"], "rb").read()) != q["sha256"]]
    check(not bad4, "prefer-disk: every copied file still hash-verified against the manifest")

    print("3d. Legacy records (full hash in fp, sha256 field null)")
    # the 1.x-era resolve wrote some records as fp="sha256:<hex>" with
    # sha256=null: dedup must group them, the strict gate must count them
    # confirmed, and the pull must verify content against the derived hash.
    lmans = os.path.join(root, "mans-legacy")
    os.makedirs(lmans, exist_ok=True)
    lshares = os.path.join(root, "shares-legacy")
    legc = b"LEGACY-CONTENT-42" * 3
    hleg = sha(legc)
    def lrec(path):
        return {"stage": "photos", "path": path, "ext": "jpg", "size": len(legc),
                "mtime": "2011-07-15T10:00:00Z", "fp": "sha256:" + hleg,
                "sha256": None, "err": None}
    for sub, rel in (("a/pics", "pics" + os.sep + "legA.jpg"),
                     ("b/backup", "backup" + os.sep + "legB.jpg")):
        d = os.path.join(lshares, sub)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, os.path.basename(rel)), "wb") as f:
            f.write(legc)
    for lbl, drive, rel in ((A, "X:", "pics\\legA.jpg"),
                            (B, "Y:", "backup\\legB.jpg")):
        with open(os.path.join(lmans, "manifest-%s-photos.jsonl" % lbl), "w", encoding="utf-8") as f:
            meta = {"_meta": 1, "disk": lbl, "drive": drive, "root": drive + "\\",
                    "stage": "photos", "scanned": "t", "resolved": "t"}
            f.write(json.dumps(meta) + "\n")
            f.write(json.dumps(lrec(rel)) + "\n")
    archive5 = os.path.join(root, "archive5")
    state5 = os.path.join(root, "state5", "copied.jsonl")
    rL = run_pull(puller, os.path.join(lmans, "manifest-*.jsonl"),
                  lshares, archive5, state5)   # NOTE: no --allow-unconfirmed
    check(rL.returncode == 0, "legacy pair pulls WITHOUT --allow-unconfirmed (counted confirmed)")
    check("copied 1" in rL.stderr and "(0 unconfirmed)" in rL.stderr,
          "legacy pair deduped, group counted confirmed")
    st5 = [json.loads(l) for l in open(state5, encoding="utf-8") if l.strip()]
    check(len(st5) == 1 and st5[0]["sha256"] == hleg,
          "legacy record content-verified against the fp-carried full hash")
    dup5 = list(csv.reader(open(os.path.join(archive5, "duplicates.csv"), encoding="utf-8")))
    check(len(dup5) == 2, "legacy duplicates.csv: header + one loser")

    print("3e. Failure recording (missing source file)")
    # a record whose file does not exist on the share: the pull must record
    # the failure in pull-errors.jsonl, copy the rest, and exit 1 - without
    # crashing the writer thread (regression: UnboundLocalError on the lazy
    # error-file, which no earlier phase ever exercised)
    fmans = os.path.join(root, "mans-fail")
    os.makedirs(fmans, exist_ok=True)
    fshare = os.path.join(root, "shares-fail", "a", "pics")
    os.makedirs(fshare, exist_ok=True)
    good = b"GOOD-CONTENT"
    with open(os.path.join(fshare, "ok.jpg"), "wb") as f:
        f.write(good)
    with open(os.path.join(fmans, "manifest-%s-photos.jsonl" % A), "w", encoding="utf-8") as f:
        f.write(json.dumps({"_meta": 1, "disk": A, "drive": "X:", "root": "X:\\",
                            "stage": "photos", "scanned": "t", "resolved": "t"}) + "\n")
        f.write(json.dumps({"stage": "photos", "path": "pics\\ok.jpg", "ext": "jpg",
                            "size": len(good), "mtime": "2020-02-02T00:00:00Z",
                            "fp": "sha256:" + sha(good), "sha256": sha(good), "err": None}) + "\n")
        f.write(json.dumps({"stage": "photos", "path": "pics\\ghost.jpg", "ext": "jpg",
                            "size": 55, "mtime": "2020-02-02T00:00:00Z",
                            "fp": None, "sha256": None, "err": None}) + "\n")
    archive6 = os.path.join(root, "archive6")
    state6 = os.path.join(root, "state6", "copied.jsonl")
    rF = run_pull(puller, os.path.join(fmans, "manifest-*.jsonl"),
                  os.path.join(root, "shares-fail"), archive6, state6)
    check(rF.returncode == 1, "missing source -> exit 1 (failure), no crash")
    check("failed 1" in rF.stderr and "copied 1" in rF.stderr,
          "good file copied, missing file recorded as failure")
    check(os.path.exists(os.path.join(archive6, "pull-errors.jsonl")),
          "pull-errors.jsonl created lazily on first failure")
    errs6 = [json.loads(l) for l in open(os.path.join(archive6, "pull-errors.jsonl"), encoding="utf-8") if l.strip()]
    check(len(errs6) == 1 and errs6[0]["src"] == "pics\\ghost.jpg",
          "pull-errors.jsonl records the failed source path")

    print("3f. Mount-point gate (unmounted --dest refused)")
    rG = subprocess.run(
        [sys.executable, puller, "pull",
         "--manifest", os.path.join(root, "manifests", "manifest-*.jsonl"),
         "--src-root", os.path.join(root, "shares"), "--dest", os.path.join(root, "not-mounted"),
         "--state", os.path.join(root, "gate-state.jsonl"), "--threads", "1"],
        capture_output=True, text=True)
    check(rG.returncode == 2 and "not a mount point" in rG.stderr,
          "pull into a bare directory refused with a clear error (exit 2)")

    print("4. Strict gate (unconfirmed probable duplicate)")
    mans2 = os.path.join(root, "manifests-unconfirmed")
    os.makedirs(mans2)
    for fn in os.listdir(mans):
        lines = [json.loads(l) for l in open(os.path.join(mans, fn), encoding="utf-8") if l.strip()]
        for recd in lines:
            if recd.get("path") == "backup\\big1.jpg":
                recd["sha256"] = None      # probable but not content-confirmed
        with open(os.path.join(mans2, fn), "w", encoding="utf-8") as f:
            for recd in lines:
                f.write(json.dumps(recd, ensure_ascii=False) + "\n")
    archive2 = os.path.join(root, "archive2")
    state2 = os.path.join(root, "state2", "copied.jsonl")
    r3 = run_pull(puller, os.path.join(mans2, "manifest-*.jsonl"),
                  shares, archive2, state2)
    check(r3.returncode == 1, "unconfirmed group refused (exit 1)")
    check("--allow-unconfirmed" in r3.stderr, "error explains the override flag")

    print("5. Pull with --allow-unconfirmed")
    r4 = run_pull(puller, os.path.join(mans2, "manifest-*.jsonl"),
                  shares, archive2, state2, extra=["--allow-unconfirmed"])
    check(r4.returncode == 0, "allow-unconfirmed pull exit 0")
    dup2 = read_csv(os.path.join(archive2, "duplicates.csv"))
    fponly = [row for row in dup2[1:] if row[6] == "fp-only"]
    check(len(fponly) == 1 and fponly[0][3].endswith("big1.jpg"),
          "the unconfirmed group is marked fp-only")

    print("6. Finalize")
    r5 = subprocess.run([sys.executable, puller, "finalize", "--dest", archive,
                         "--state", state, "--db", db],
                        capture_output=True, text=True)
    check(r5.returncode == 0, "finalize exit 0 (stderr: %s)" % r5.stderr.strip()[:120])
    con = sqlite3.connect(db)
    cols = [c[1] for c in con.execute("PRAGMA table_info(files)")]
    check("fp" in cols, "index.db files table has the fp column")
    n_files = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    n_dup = con.execute("SELECT COUNT(*) FROM duplicates").fetchone()[0]
    check(n_files == 6, "index has 6 files")
    check(n_dup == 4, "index has 4 duplicate rows")
    mism = 0
    for dst, s256 in con.execute("SELECT dst, sha256 FROM files"):
        if sha(open(dst, "rb").read()) != s256:
            mism += 1
    check(mism == 0, "every indexed sha256 matches the archived bytes")
    con.close()

    prov = read_csv(os.path.join(archive, "provenance.csv"))
    check(prov[0] == ["dst", "disk", "src", "stage", "sha256"],
          "provenance.csv has the 5-column header")
    img = [r for r in prov[1:] if r[0].endswith("IMG_001.jpg")]
    check(img and img[0][1] == A and img[0][2] == "pics\\IMG_001.jpg",
          "provenance maps the archived file back to original disk and full path")

    print()
    if FAILED == 0:
        print("T4 PASSED: %d checks. The puller is ready for the real manifests." % PASSED)
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)
        else:
            print("Kept for inspection: %s" % root)
        return 0
    print("T4 FAILED: %d check(s). Kept for inspection: %s" % (FAILED, root))
    return 1


if __name__ == "__main__":
    sys.exit(main())
