
#!/usr/bin/env python3
"""cloudsync.py - prepare deduplicated, verified uploads to Jottacloud (or any
rclone remote) from the curated archive and/or raw source disks.

rclone does the transfers (native jottacloud backend, MD5-verified uploads);
this tool does what rclone cannot: GLOBAL content dedup, so nothing already
in the cloud (from any earlier backup era, under any path) and nothing
duplicated across local sources is ever transferred twice.

Flow:
  1. rclone lsf <remote> --recursive --hash MD5  ->  the remote MD5 set
  2. walk each --source (media-filtered via mediatypes.cfg), MD5 every file
     (cached by path+size+mtime: reruns and Ctrl+C cost almost nothing)
  3. dedup, cheapest-skip-first: content already in the cloud is skipped;
     across sources the EARLIER source wins (archive before raw disks);
     within a source the first path wins
  4. write one rclone --files-from upload list per source, audit CSVs for
     everything skipped, and print the exact rclone copy commands

Uploads are ONE-WAY (local -> cloud). The cloud is never a source for the
archive; it is the off-site second copy.

Usage:
  python3 cloudsync.py --remote jotta:MediaArchive \\
      --source /mnt/archive \\
      --source "/run/media/.../Documents and Settings:inbox/M-2A70AD0D" \\
      --out /srv/state/cloud --cfg mediatypes.cfg --threads 4

A --source is PATH[:REMOTE_SUBPATH]; the subpath places that source in its
own remote folder (default: the remote root). Then run the printed rclone
commands verbatim.
"""
import argparse
import csv
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

VERSION = "1.4"


def err(msg):
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()


def load_cfg(path):
    """mediatypes.cfg -> {ext: stage}. Same parsing as localindex/diskpuller."""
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
            ext_stage = {}
            for name, exts in stages:
                for e in exts:
                    ext_stage.setdefault(e, name)
            return ext_stage
    err("WARN: config '%s' not found or empty; assuming default stages (photos/clips)." % path)
    ext_stage = {}
    for name, exts in [("photos", "jpg jpeg jpe heic heif cr2 crw nef nrw arw dng orf rw2 raf sr2 srf pef 3fr x3f mrw erf dcr kdc r3d fff iiq tif tiff".split()),
                       ("clips", "mov avi mp4 m4v mpg mpeg mts m2ts 3gp wmv dv mod tod".split())]:
        for e in exts:
            ext_stage.setdefault(e, name)
    return ext_stage


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_md5(s):
    return len(s) == 32 and all(c in "0123456789abcdef" for c in s)

def is_md5(s):
    return len(s) == 32 and all(c in "0123456789abcdef" for c in s)


def merge_md5_file(path, label, remote_md5):
    """Parse one MD5 reference file into the dedup pool. Tolerates all
    project formats (lsf 'md5;path', audit 'md5<TAB>path<TAB>size',
    md5.cache 'abs<TAB>size<TAB>mtime<TAB>md5'). Returns count added."""
    added = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            toks = [t for t in line.replace(";", "\t").split("\t") if t.strip()]
            if not toks:
                continue
            h = None
            if is_md5(toks[0].strip()):
                h = toks[0].strip()
            elif is_md5(toks[-1].strip()):
                h = toks[-1].strip()
            if h and h not in remote_md5:
                remote_md5[h] = label
                added += 1
    return added

def fmt_mtime(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main():
    ap = argparse.ArgumentParser(description="prepare deduplicated rclone uploads")
    ap.add_argument("--remote", required=True, help="rclone remote:path, e.g. jotta:MediaArchive")
    ap.add_argument("--source", action="append", required=True,
                    help="local dir, PATH[:REMOTE_SUBPATH]; repeatable; earlier sources win")
    ap.add_argument("--out", required=True, help="directory for lists, reports and the md5 cache")
    ap.add_argument("--cfg", default="mediatypes.cfg")
    ap.add_argument("--rclone", default="rclone", help="rclone binary (a stub for testing)")
    ap.add_argument("--dedup-remote", default=None,
                    help="list MD5s from this path instead of --remote (account-wide skip, e.g. 'jotta:')")
    ap.add_argument("--md5-file", action="append", default=[], metavar="FILE",
                    help="load extra MD5s from a file into the dedup set - repeatable. "
                         "Accepts any of the project formats (lsf 'md5;path', audit "
                         "'md5\tpath\tsize', md5.cache 'abs\tsize\tmtime\tmd5'). "
                         "Use for content the --remote/--dedup-remote listing cannot see: "
                         "the Photos and Sync mountpoints (phone trove, Sync DCIM), or a "
                         "reference set from another machine.")
    ap.add_argument("--md5-remote", action="append", default=[], metavar="REMOTE_PATH",
                    help="download MD5 reference files from this remote folder and merge "
                         "them into the dedup set - repeatable. Central registry pattern: "
                         "push reference files (e.g. phone-md5.txt, sync-md5.txt) to "
                         "REMOTE_PATH once, then any machine harvests with full dedup "
                         "without manual copies. Downloaded and parsed, not listed.")
    ap.add_argument("--trash-remote", action="append", default=[], metavar="REMOTE_PATH",
                    help="harvest the cloud TRASH at this remote path into the delete-block "
                         "set - repeatable. Files whose content matches are NEVER uploaded "
                         "(skipped-as-trash.csv), so deleted media cannot be re-pushed from "
                         "any source. The set is saved to trash-md5.txt in --out; push that "
                         "to the .md5-registry to share the delete list across machines.")
    ap.add_argument("--threads", type=int, default=4)
    args = ap.parse_args()

    if not os.path.exists(args.out):
        os.makedirs(args.out, exist_ok=True)
    ext_stage = load_cfg(args.cfg)

    # ---- 1. the remote MD5 set (one listing walk) --------------------------
    list_root = args.dedup_remote or args.remote
    err("cloudsync %s: listing %s ..." % (VERSION, list_root))
    try:
        proc = subprocess.run(
            [args.rclone, "lsf", list_root, "--recursive", "--files-only",
             "--hash", "MD5", "--format", "ph", "--separator", ";"],
            capture_output=True, text=True)
    except FileNotFoundError:
        err("ERROR: rclone not found - install it (sudo apt install rclone) or pass --rclone.")
        sys.exit(2)
    if proc.returncode != 0:
        if "directory not found" in proc.stderr:
            err("remote folder does not exist yet - starting fresh (nothing to skip)")
        else:
            err("ERROR: rclone lsf failed: %s" % proc.stderr.strip())
            sys.exit(2)
    remote_md5 = {}      # md5 -> remote path (first seen)
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = [p for p in line.split(";") if p != ""]
        if not parts:
            continue
        if len(parts) >= 2 and is_md5(parts[0]):
            h, p = parts[0], parts[-1]
        elif len(parts) >= 2 and is_md5(parts[-1]):
            p, h = parts[0], parts[-1]
        else:
            p, h = parts[0], ""
        if h and h not in remote_md5:
            remote_md5[h] = p
    err("remote: %d files with MD5" % len(remote_md5))

    # ---- 1b. extra MD5 sets: --md5-file (local) / --md5-remote (cloud) ----
    # ---- Covers content the --remote/--dedup-remote listing cannot see: ----
    # ---- the Photos and Sync mountpoints, or another machine's set.     ----
    for mf in args.md5_file:
        try:
            added = merge_md5_file(mf, "md5-file:%s" % os.path.basename(mf), remote_md5)
        except OSError as e:
            err("ERROR: cannot read --md5-file %s: %s" % (mf, e))
            sys.exit(2)
        err("md5-file %s: +%d new MD5s (merged dedup set: %d)" % (mf, added, len(remote_md5)))

    # --md5-remote: a cloud registry is DOWNLOADED and parsed, not listed -
    # an lsf listing would return the MD5 of the registry FILE itself.
    for mr in args.md5_remote:
        err("md5-remote: fetching %s ..." % mr)
        tmp = tempfile.mkdtemp(prefix="cloudsync-registry-")
        proc = subprocess.run(
            [args.rclone, "copy", mr, tmp, "--transfers", str(max(1, args.threads))],
            capture_output=True, text=True)
        if proc.returncode != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            if "directory not found" in proc.stderr:
                err("WARN: %s does not exist - no registry MD5s merged" % mr)
                continue
            err("ERROR: rclone copy failed on %s: %s" % (mr, proc.stderr.strip()))
            sys.exit(2)
        added = 0
        for fn in sorted(os.listdir(tmp)):
            fp = os.path.join(tmp, fn)
            if not os.path.isfile(fp):
                continue
            try:
                added += merge_md5_file(fp, "md5-remote:%s/%s" % (mr.rstrip("/"), fn), remote_md5)
            except OSError as e:
                err("WARN: cannot parse registry file %s: %s" % (fn, e))
        shutil.rmtree(tmp, ignore_errors=True)
        err("md5-remote %s: +%d new MD5s (merged dedup set: %d)" % (mr, added, len(remote_md5)))

    # ---- 1c. the cloud TRASH: a NEGATIVE reference set (the delete list) ----
    # ---- Content deliberately deleted in the cloud must never be re-pushed ----
    # ---- from any source. Harvested once, saved to trash-md5.txt, shared   ----
    # ---- via the registry like any other reference set.                    ----
    trash_md5 = {}   # md5 -> trash path
    for tr in args.trash_remote:
        err("trash: listing %s ..." % tr)
        try:
            proc = subprocess.run(
                [args.rclone, "lsf", tr, "--recursive", "--files-only",
                 "--hash", "MD5", "--format", "ph", "--separator", ";"],
                capture_output=True, text=True)
        except FileNotFoundError:
            err("ERROR: rclone not found - install it or pass --rclone.")
            sys.exit(2)
        if proc.returncode != 0:
            if "directory not found" in proc.stderr:
                err("WARN: trash path %s does not exist - no trash skip set" % tr)
                continue
            err("ERROR: rclone lsf failed on trash %s: %s" % (tr, proc.stderr.strip()))
            sys.exit(2)
        got = 0
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            parts = [q for q in line.split(";") if q != ""]
            if not parts:
                continue
            if len(parts) >= 2 and is_md5(parts[0]):
                h, q = parts[0], parts[-1]
            elif len(parts) >= 2 and is_md5(parts[-1]):
                q, h = parts[0], parts[-1]
            else:
                continue
            if h and h not in trash_md5:
                trash_md5[h] = q
                got += 1
        if got == 0:
            err("WARN: trash %s listed 0 files with MD5 - if the web UI shows "
                "trash items, the path or root recursion is wrong (house rule: "
                "try lsjson --recursive --hash per folder)" % tr)
        else:
            err("trash %s: %d files with MD5 (delete-block set: %d)" % (tr, got, len(trash_md5)))
    if trash_md5:
        tpath = os.path.join(args.out, "trash-md5.txt")
        with open(tpath, "w", encoding="utf-8") as tf:
            for h, q in sorted(trash_md5.items()):
                tf.write("%s\t%s\t0\n" % (h, q))
        err("delete list: %d MD5s -> %s" % (len(trash_md5), tpath))
        err("SHARE (optional): rclone copy %s <your .md5-registry path>/" % shlex.quote(tpath))

    # ---- 2. enumerate + MD5 the sources (cached, incremental) --------------
    cache_path = os.path.join(args.out, "md5.cache")
    cache = {}
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8") as f:
            for line in f:
                q = line.rstrip("\n").split("\t")
                if len(q) == 4:
                    cache[q[0]] = (q[1], q[2], q[3])
    sources = []
    for spec in args.source:
        if ":" in spec:
            root, sub = spec.rsplit(":", 1)
        else:
            root, sub = spec, ""
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            err("ERROR: source %s is not a directory" % root)
            sys.exit(2)
        sources.append({"root": root, "sub": sub.strip("/"), "files": []})

    todo = []
    abs_of = {}
    for src in sources:
        n = 0
        for dirpath, dirnames, filenames in os.walk(src["root"]):
            dirnames.sort()
            for fn in sorted(filenames):
                ext = os.path.splitext(fn)[1][1:].lower()
                if ext not in ext_stage:
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    st = os.lstat(p)
                except OSError as e:
                    err("  stat failed: %s (%s)" % (p, e))
                    continue
                if os.path.islink(p):
                    continue
                rel = os.path.relpath(p, src["root"]).replace(os.sep, "/")
                r = {"src": src, "abs": p, "rel": rel,
                     "size": st.st_size, "mtime": fmt_mtime(st.st_mtime), "md5": None}
                src["files"].append(r)
                n += 1
                c = cache.get(p)
                if c and c[0] == str(r["size"]) and c[1] == r["mtime"]:
                    r["md5"] = c[2]
                else:
                    todo.append(r)
                    abs_of[id(r)] = p
        err("source %s: %d media files" % (src["root"], n))

    reused = sum(1 for s in sources for f in s["files"] if f["md5"])
    err("MD5: %d reused from cache, %d to compute with %d threads ..." %
        (reused, len(todo), max(1, args.threads)))
    cache_f = open(cache_path, "a", encoding="utf-8")   # incremental: Ctrl+C-safe
    pend = [0]
    lock = threading.Lock()
    done = [0]
    bytes_done = [0]
    t0 = time.time()
    todo_n = len(todo)
    todo_bytes = sum(r["size"] for r in todo)
    nthreads = max(1, args.threads)
    live = sys.stderr.isatty()          # in-place panel on a terminal,
    panel_len = nthreads + 1            # classic 500-file ticks in logs/tests
    last_draw = [0.0]
    cur = {}                            # thread slot -> (file name, size)
    slot_map = {}                       # thread ident -> slot index

    def panel():
        el = max(time.time() - t0, 0.001)
        mbps = bytes_done[0] / el / 1e6
        eta = (todo_bytes - bytes_done[0]) / max(bytes_done[0], 1) * el
        lines = ["[hash] %d/%d files  %.1f/%.1f GB  %.1f MB/s  ETA %dh%02dm" %
                 (done[0], todo_n, bytes_done[0] / 1e9, todo_bytes / 1e9,
                  mbps, eta // 3600, (eta % 3600) // 60)]
        for i in range(nthreads):
            st = cur.get(i)
            if st:
                lines.append("  t%d: %s (%.1f MB)" % (i + 1, st[0], st[1] / 1e6))
            else:
                lines.append("  t%d: -" % (i + 1))
        if last_draw[0]:
            sys.stderr.write("\x1b[%dA" % (panel_len - 1))
        for ln in lines:
            sys.stderr.write("\r\x1b[K" + ln + "\n")
        sys.stderr.flush()
        last_draw[0] = time.time()

    def maybe_draw(force=False):
        if not live:
            return
        if force or time.time() - last_draw[0] >= 0.3:
            panel()

    def hash_one(r):
        ident = threading.get_ident()
        nm = os.path.basename(abs_of[id(r)])
        if len(nm) > 48:
            nm = "..." + nm[-45:]
        with lock:
            slot = slot_map.setdefault(ident, len(slot_map))
            cur[slot] = (nm, r["size"])
            maybe_draw()
        try:
            h = md5_file(abs_of[id(r)])
        except OSError as e:
            with lock:
                cur.pop(slot, None)
            return (r, None, str(e))
        with lock:
            cur.pop(slot, None)
            done[0] += 1
            bytes_done[0] += r["size"]
            if live:
                maybe_draw(force=(done[0] == todo_n))
            elif done[0] % 500 == 0 or done[0] == todo_n:
                rate = done[0] / max(time.time() - t0, 0.001)
                eta = (todo_n - done[0]) / max(rate, 0.001)
                err("  hashed %d/%d (%.0f files/s, ETA %dm%02ds)" %
                    (done[0], todo_n, rate, eta // 60, eta % 60))
        return (r, h, None)

    hash_errs = 0
    try:
        with ThreadPoolExecutor(max_workers=max(1, args.threads)) as ex:
            for r, h, e in ex.map(hash_one, todo):
                if h is None:
                    r["err"] = e
                    hash_errs += 1
                    continue
                r["md5"] = h
                cache_f.write("%s\t%d\t%s\t%s\n" % (r["abs"], r["size"], r["mtime"], h))
                pend[0] += 1
                if pend[0] % 200 == 0:
                    cache_f.flush()
    except KeyboardInterrupt:
        cache_f.flush()
        cache_f.close()
        err("INTERRUPTED - %d of %d hashed; every hash is cached."
            " Re-run the same command to resume." % (reused + done[0], reused + len(todo)))
        sys.exit(130)
    cache_f.flush()
    cache_f.close()
    if hash_errs:
        err("WARN: %d files could not be read/hashed (excluded from the upload)" % hash_errs)

    # ---- 3. dedup: remote first, then source order, then path order --------
    seen = {}           # md5 -> (source index, abs)
    uploads = [[] for _ in sources]
    already_remote = []  # content already in the cloud
    skipped_trash = []   # content deliberately deleted in the cloud
    local_dupes = []     # content duplicated across/within local sources
    for si, src in enumerate(sources):
        for r in sorted(src["files"], key=lambda x: x["rel"]):
            if r["md5"] is None:
                continue
            if r["md5"] in remote_md5:
                already_remote.append([r["abs"], r["md5"], remote_md5[r["md5"]]])
                continue
            if r["md5"] in trash_md5:
                skipped_trash.append([r["abs"], r["md5"], trash_md5[r["md5"]]])
                continue
            if r["md5"] in seen:
                wsi, wabs = seen[r["md5"]]
                local_dupes.append([r["abs"], wabs, "source %d" % wsi])
                continue
            seen[r["md5"]] = (si, r["abs"])
            uploads[si].append(r["rel"])

    # ---- 4. outputs ----------------------------------------------------------
    cmds = []
    for si, src in enumerate(sources):
        lst = os.path.join(args.out, "upload-%d.txt" % si)
        with open(lst, "w", encoding="utf-8") as f:
            f.write("\n".join(uploads[si]) + ("\n" if uploads[si] else ""))
        dest = args.remote.rstrip("/") + ("/" + src["sub"] if src["sub"] else "")
        cmds.append("rclone copy %s %s --files-from %s --checksum --progress --transfers %d --stats-one-line" %
                    (shlex.quote(src["root"]), shlex.quote(dest), shlex.quote(lst), max(1, args.threads)))
    def write_csv(name, header, rows):
        if rows:
            with open(os.path.join(args.out, name), "w", newline="", encoding="utf-8") as cf:
                w = csv.writer(cf)
                w.writerow(header)
                w.writerows(rows)
    write_csv("already-in-cloud.csv", ["local_path", "md5", "remote_path"], already_remote)
    write_csv("skipped-as-trash.csv", ["local_path", "md5", "trash_path"], skipped_trash)
    write_csv("local-duplicates.csv", ["loser_path", "winner_path", "winner_source"], local_dupes)

    err("summary: %d to upload, %d already in the cloud (skipped), "
        "%d in cloud trash (skipped - delete list), %d local duplicates (skipped)" %
        (sum(len(u) for u in uploads), len(already_remote),
         len(skipped_trash), len(local_dupes)))
    for c in cmds:
        err("RUN: " + c)
    sys.exit(0)


if __name__ == "__main__":
    main()
