
#!/usr/bin/env python3
"""diskpuller.py — Linux-side puller for the Windows media disk migration.

Reads JSONL manifests produced by diskindexer.exe (Windows), pulls unique files
from mounted read-only SMB shares, verifies them, and records progress in an
append-only state file. --src-root points at a directory containing one or more
mounted shares: each manifest's disk is matched to its share automatically by
fingerprint (sample paths + exact sizes), so share/mount names don't matter.
A second subcommand ('finalize') runs exiftool/ffprobe on the LOCAL copies (per
the stage's 'tool' in mediatypes.cfg), reorganizes them into EXIF-date folders,
and builds the final SQLite index.

Python 3.8+, standard library only. exiftool and ffprobe needed for 'finalize'
stages with tool = exif / video.

Usage:
  python3 diskpuller.py pull   --manifest '/srv/manifests/manifest-*.jsonl' \
                                --src-root /mnt/shares --dest /mnt/archive
  python3 diskpuller.py finalize --dest /mnt/archive --db /srv/index.db \
                                 --cfg /srv/manifests/mediatypes.cfg
"""
import argparse
import csv
import datetime as dt
import errno
import glob
import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading

CHUNK = 1024 * 1024
EMPTY_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
LABEL_RE = re.compile(r"manifest-(.+)-([A-Za-z][A-Za-z0-9_]*)\.jsonl$")
EXIF_DATE_RE = re.compile(r"^(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2})")
ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def err(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- manifest input
def load_manifests(patterns):
    """Yield (label, record) for every manifest line matched by the patterns."""
    seen = 0
    for pat in patterns:
        for path in sorted(glob.glob(pat)):
            m = LABEL_RE.search(os.path.basename(path))
            label = m.group(1) if m else os.path.basename(path)
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError as e:
                        err("WARN: bad JSON line in %s: %s" % (path, e))
                        continue
                    if not isinstance(r, dict):
                        err("WARN: non-object line in %s, skipped" % path)
                        continue
                    if "_meta" in r:
                        continue   # manifest header line (disk label, drive, scan time)
                    seen += 1
                    yield label, r
    err("Loaded %d manifest records." % seen)


def src_file(src_root, rel_path):
    parts = [p for p in rel_path.split("\\") if p not in ("", ".")]
    return os.path.join(src_root, *parts)


# ------------------------------------------------------------- share matching
def match_share_dir(base, recs):
    """Locate the mounted share for one disk under `base`.

    CIFS cannot expose a Windows volume serial, so we fingerprint instead:
    sample records (path + exact size) are probed against `base` itself and its
    immediate subdirectories. A directory where a majority of samples exist
    with exactly the right size is that disk's share. Share and mount names are
    irrelevant; the content identifies the disk.
    Returns (dir, best_score, samples_tested); dir is None on no match."""
    samples = [r for r in recs if r.get("path") and isinstance(r.get("size"), int)]
    if not samples:
        return None, 0, 0
    step = max(1, len(samples) // 5)
    samples = samples[::step][:5]
    candidates = [base]
    try:
        candidates += [os.path.join(base, d) for d in sorted(os.listdir(base))
                       if os.path.isdir(os.path.join(base, d))]
    except OSError:
        pass
    best, best_score = None, 0
    for cand in candidates:
        score = 0
        for r in samples:
            p = src_file(cand, r["path"])
            try:
                if os.path.isfile(p) and os.path.getsize(p) == r["size"]:
                    score += 1
            except OSError:
                pass
        if score > best_score:
            best, best_score = cand, score
    need = max(1, (len(samples) + 1) // 2)   # majority of samples
    if best_score >= need:
        return best, best_score, len(samples)
    return None, best_score, len(samples)


# ---------------------------------------------------------------- state file
def load_state(state_path):
    """State: one JSON object per line: {disk,src,dst,sha256,size,mtime,stage,ext}."""
    records = []
    if os.path.exists(state_path):
        with open(state_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    # A torn last line after a crash: ignore it, the .part retry covers it.
                    continue
    return records


def state_keys(records):
    return set((r["disk"], r["src"]) for r in records)


def state_shas(records):
    return set(r["sha256"] for r in records if r.get("sha256"))


def state_fps(records):
    return set((r.get("size"), r.get("fp")) for r in records if r.get("fp"))


# ---------------------------------------------------------------- stage config
DEFAULT_STAGE_TOOLS = {"photos": "exif", "clips": "video"}


def load_stage_tools(cfg_path):
    """Stage name -> handler: 'exif' (photos), 'video', or 'none'.
    Mirrors mediatypes.cfg used by diskindexer.exe, so the Linux side knows
    what to do with each stage's folder. Keep the file identical on both machines."""
    import configparser
    if cfg_path and os.path.exists(cfg_path):
        cp = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
        cp.read(cfg_path, encoding="utf-8")
        return dict((s, cp.get(s, "tool", fallback="none").strip().lower())
                    for s in cp.sections())
    err("WARN: config %r not found; assuming default stages (photos/clips)."
        % (cfg_path or "mediatypes.cfg"))
    return dict(DEFAULT_STAGE_TOOLS)


# ---------------------------------------------------------------- dedup logic
def choose_winners(manifest_items):
    """Pick one winner per duplicate group, ACROSS ALL DISKS.

    Groups are formed by identical (size + fingerprint) - the same evidence
    Windows' --resolve used. A group is 'confirmed' when every member carries
    a full sha256. Filename is deliberately NOT part of matching (renames are
    the common duplicate pattern); it is reported in duplicates.csv as a
    human-review signal instead.
    Returns (to_pull, dup_pairs); each dup pair is ((wlabel,wr),(dlabel,dr),confirmed)."""
    def sha_of(r):
        """Content hash when one is known: the sha256 field, or a legacy
        record's full hash carried in fp ("sha256:<hex>", sha256 field null).
        Returns None for p64/h16 fingerprints (partial evidence only)."""
        s = r.get("sha256")
        if s:
            return s
        fp0 = r.get("fp") or ""
        return fp0[7:] if fp0.startswith("sha256:") else None

    by_key = {}
    orphans = []
    for label, r in manifest_items:
        fp = r.get("fp")
        sha = r.get("sha256")
        if fp:
            key = (r.get("size"), fp)
        elif sha:
            key = (r.get("size"), "sha256:" + sha)   # legacy manifests without fp
        else:
            key = None
        if key is None:
            orphans.append((label, r))
        else:
            by_key.setdefault(key, []).append((label, r))

    to_pull = list(orphans)
    dup_pairs = []
    for key, group in by_key.items():
        if len(group) < 2:
            to_pull.append(group[0])
            continue
        group.sort(key=lambda t: (len(t[1]["path"]), t[1]["path"]))
        confirmed = all(sha_of(t[1]) for t in group)
        to_pull.append(group[0])
        for loser in group[1:]:
            dup_pairs.append((group[0], loser, confirmed))
    return to_pull, dup_pairs


# ---------------------------------------------------------------- copy + verify
def dest_slot(dest, stage, mtime_iso, name):
    """Initial placement: <dest>/<stage>/<YYYY>/<YYYY-MM>/<name> from file mtime."""
    stage = re.sub(r"[^A-Za-z0-9_-]", "_", stage)   # stage names become folder names
    m = ISO_RE.match(mtime_iso or "")
    year, month = (m.group(1), m.group(1) + "-" + m.group(2)) if m else ("0000", "0000-00")
    base = os.path.join(dest, stage, year, month)
    stem, ext = os.path.splitext(name)
    candidate = os.path.join(base, name)
    n = 2
    while os.path.exists(candidate) or os.path.exists(candidate + ".part"):
        # .part counts as taken too: a parallel worker may have reserved the
        # name and be streaming into it right now.
        candidate = os.path.join(base, "%s~%d%s" % (stem, n, ext))
        n += 1
    return candidate


def copy_verified(src, dst, expect_size, expect_sha, mtime_iso):
    """Stream src -> dst while hashing. Verify size always, sha256 when the
    manifest has one. The full sha256 of the copied bytes is ALWAYS computed
    (the bytes are in RAM anyway) and returned, so the archive ends with a
    complete verified hash registry even for files Windows never fully hashed.
    Writes to <dst>.part and atomically renames, so crashes never leave a
    half-written file posing as a copy."""
    h = hashlib.sha256()
    got = 0
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    part = dst + ".part"
    with open(src, "rb") as fi, open(part, "wb") as fo:
        while True:
            b = fi.read(CHUNK)
            if not b:
                break
            got += len(b)
            h.update(b)
            fo.write(b)
    if got != expect_size:
        raise IOError("size mismatch: got %d, expected %d" % (got, expect_size))
    if expect_sha and h.hexdigest() != expect_sha:
        raise IOError("SHA-256 mismatch (source file changed or corrupt transfer)")
    os.replace(part, dst)
    if mtime_iso:
        try:
            t = dt.datetime.strptime(mtime_iso, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=dt.timezone.utc).timestamp()
            os.utime(dst, (t, t))
        except ValueError:
            pass
    return h.hexdigest()


def cmd_pull(args):
    manifest_items = list(load_manifests(args.manifest))
    if not manifest_items:
        err("ERROR: no manifest records matched %r" % (args.manifest,))
        return 1

    state = load_state(args.state)
    already = state_keys(state)
    have_shas = state_shas(state)
    have_fps = state_fps(state)

    to_pull, dup_pairs = choose_winners(manifest_items)
    unconfirmed = [p for p in dup_pairs if not p[2]]
    err("Files to consider: %d. Winners: %d. Duplicate records: %d (%d unconfirmed)."
        % (len(manifest_items), len(to_pull), len(dup_pairs), len(unconfirmed)))

    # Strict gate: probable duplicates must be content-confirmed by --resolve
    # on Windows before we refuse to copy the extra bytes.
    if unconfirmed and not args.allow_unconfirmed:
        err("ERROR: %d duplicate pair(s) are probable (size + partial fingerprint) but not content-confirmed." % len(unconfirmed))
        err("       Run:  diskindexer.exe --resolve <manifestsDir>   on Windows, all disks attached, then pull again.")
        err("       To proceed on fingerprint evidence anyway: --allow-unconfirmed (such groups are marked 'fp-only').")
        return 1

    # Match every manifest's disk to its mounted share under --src-root.
    groups = {}
    for label, r in manifest_items:
        groups.setdefault(label, []).append(r)
    label_dirs = {}
    for label in sorted(groups):
        d, score, n = match_share_dir(args.src_root, groups[label])
        if d is None:
            err("ERROR: no matching share for disk %s under %s (best candidate matched %d/%d samples)."
                % (label, args.src_root, score, n))
        else:
            label_dirs[label] = d
            err("Disk %s -> %s" % (label, d))
    missing = sorted(set(groups) - set(label_dirs))
    if missing:
        err("Skipping %d disk(s) with no matching share: %s" % (len(missing), ", ".join(missing)))
    to_pull = [t for t in to_pull if t[0] in label_dirs]
    to_pull.sort(key=lambda t: (t[0], t[1]["path"]))   # coherent per-disk progress
    if not to_pull:
        err("ERROR: nothing to pull (no share matched any manifest under %s)." % args.src_root)
        return 1

    os.makedirs(args.dest, exist_ok=True)
    # A --dest that is not a mount point is how a full SYSTEM disk happens:
    # after a reboot the archive disk does not remount, and the pull happily
    # fills the bare directory on the root filesystem. Refuse that.
    if not os.path.ismount(args.dest):
        if not getattr(args, "allow_unmounted_dest", False):
            err("ERROR: --dest %s is not a mount point. Mount the archive disk first"
                " (after a reboot it does NOT remount by itself). If you really want"
                " to write into a plain directory, pass --allow-unmounted-dest." % args.dest)
            return 2
        err("WARN: --dest %s is not a mount point; writing into a directory on the"
            " system filesystem." % args.dest)

    os.makedirs(os.path.dirname(args.state) or ".", exist_ok=True)
    state_f = open(args.state, "a", encoding="utf-8")
    errors_path = os.path.join(args.dest, "pull-errors.jsonl")
    errors_f = None   # created lazily: a pull with no failures leaves no error file

    # Duplicates report: which paths lost, and to which winner. same_name and
    # confirmed are REVIEW SIGNALS for the human; neither is a matching criterion.
    dup_csv = os.path.join(args.dest, "duplicates.csv")
    reported = set()
    if os.path.exists(dup_csv):
        with open(dup_csv, newline="", encoding="utf-8") as cf:
            for row in csv.reader(cf):
                if len(row) >= 4:
                    reported.add((row[2], row[3]))  # (dup_disk, dup_src)
    new_dups = 0
    write_header = not os.path.exists(dup_csv) or os.path.getsize(dup_csv) == 0
    with open(dup_csv, "a", newline="", encoding="utf-8") as cf:
        w = csv.writer(cf)
        if write_header:
            w.writerow(["winner_disk", "winner_src", "dup_disk", "dup_src",
                        "size", "sha256", "confirmed", "same_name"])
        for (wlabel, wr), (dlabel, dr), confirmed in dup_pairs:
            if (dlabel, dr["path"]) in reported:
                continue  # already reported on a previous resume
            same_name = str(wr["path"].split("\\")[-1]).lower() == str(dr["path"].split("\\")[-1]).lower()
            w.writerow([wlabel, wr["path"], dlabel, dr["path"], dr["size"],
                        wr.get("sha256") or "", "yes" if confirmed else "fp-only",
                        "yes" if same_name else ""])
            reported.add((dlabel, dr["path"]))
            new_dups += 1

    # Parallel copy with a single state writer. Invariants that make this safe:
    # - state_f, errors_f and the progress printer are touched ONLY by the
    #   writer thread (append-only log, same crash semantics as sequential).
    # - dest_slot is called under a lock and the .part file is created inside
    #   the same lock, so two workers can never race a filename collision.
    # - cross-run duplicate checks use the state loaded at startup (static),
    #   so the producer can apply them without sharing mutable structures.
    copied = skipped = failures = 0
    nthr = max(1, getattr(args, "threads", 1))
    task_q = queue.Queue(maxsize=max(8, nthr * 4))
    res_q = queue.Queue()
    alloc_lock = threading.Lock()
    STOP = object()
    disk_full = threading.Event()   # destination ENOSPC -> clean abort

    def worker():
        while True:
            item = task_q.get()
            if item is STOP:
                return
            label, r, read_label, read_path = item
            fp = r.get("fp")
            sha = r.get("sha256")
            if sha is None:
                # legacy record: full hash travels in fp ("sha256:<hex>")
                if fp and fp.startswith("sha256:"):
                    sha = fp[7:]
            src = src_file(label_dirs[read_label], read_path)
            name = r["path"].split("\\")[-1]
            try:
                with alloc_lock:
                    dst = dest_slot(args.dest, r["stage"], r.get("mtime"), name)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    with open(dst + ".part", "wb"):
                        pass   # reserve the name against parallel collisions
            except OSError as e:
                res_q.put(("err", label, r["path"], "", "dest: " + str(e)))
                if e.errno == errno.ENOSPC:
                    disk_full.set()
                    return
                continue
            try:
                got_sha = copy_verified(src, dst, r["size"], sha, r.get("mtime"))
                rec = {"disk": label, "src": r["path"], "dst": dst,
                       "sha256": got_sha, "fp": fp, "size": r["size"],
                       "mtime": r.get("mtime"), "stage": r["stage"],
                       "ext": r["ext"]}
                if read_label != label:
                    # read from a faster disk; state keeps the winner's
                    # provenance (disk/src) and records where the bytes
                    # actually came from for audit
                    rec["alt_disk"] = read_label
                    rec["alt_src"] = read_path
                res_q.put(("ok", rec))
            except Exception as e:
                if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                    disk_full.set()      # disk filled mid-copy: stop feeding
                res_q.put(("err", label, r["path"], dst, str(e)))

    def writer():
        nonlocal copied, failures, errors_f
        while True:
            item = res_q.get()
            if item is STOP:
                return
            if item[0] == "ok":
                state_f.write(json.dumps(item[1], ensure_ascii=False) + "\n")
                state_f.flush()
                copied += 1
                if copied % 200 == 0:
                    err("  copied %d files ..." % copied)
            else:
                _, label, src_path, dst, msg = item
                part = dst + ".part"
                if os.path.exists(part):
                    os.unlink(part)
                failures += 1
                if errors_f is None:
                    errors_f = open(errors_path, "a", encoding="utf-8")
                errors_f.write(json.dumps({"disk": label, "src": src_path, "err": msg},
                                          ensure_ascii=False) + "\n")
                errors_f.flush()
                err("FAIL: %s :: %s" % (src_path, msg))

    threads = [threading.Thread(target=worker) for _ in range(nthr)]
    wthread = threading.Thread(target=writer)
    for t in threads:
        t.start()
    wthread.start()

    prefer = [d for d in args.prefer_disk if d in label_dirs]
    if args.prefer_disk and not prefer:
        err("WARN: none of the --prefer-disk labels match mounted disks; ignoring.")
    winner_alt = {}
    for (wlabel, wr), (dlabel, dr), confirmed in dup_pairs:
        winner_alt.setdefault((wlabel, wr["path"]), []).append((dlabel, dr))
    alt_reads = 0

    for label, r in to_pull:
        if disk_full.is_set():
            break
        if (label, r["path"]) in already:
            skipped += 1
            continue
        sha = r.get("sha256")
        fp = r.get("fp")
        if (fp and (r["size"], fp) in have_fps) or (sha and sha in have_shas):
            # Same content already pulled in an earlier run/disk: record as duplicate.
            skipped += 1
            with open(dup_csv, "a", newline="", encoding="utf-8") as cf:
                csv.writer(cf).writerow(["(pulled-earlier)", "", label, r["path"], r["size"],
                                         sha or "", "", ""])
            continue
        read_label, read_path = label, r["path"]
        if prefer:
            alts = winner_alt.get((label, r["path"]))
            if alts:
                for plabel in prefer:
                    if plabel == label:
                        break
                    for dlabel, dr in alts:
                        if dlabel == plabel:
                            read_label, read_path = dlabel, dr["path"]
                            break
                    if read_label != label:
                        break
        if read_label != label:
            alt_reads += 1
        task_q.put((label, r, read_label, read_path))

    for _ in threads:
        task_q.put(STOP)
    for t in threads:
        t.join()
    res_q.put(STOP)
    wthread.join()
    state_f.close()
    if errors_f:
        errors_f.close()
    err("Pull finished: copied %d, skipped (already present) %d, failed %d, duplicates recorded %d."
        % (copied, skipped, failures, new_dups))
    if alt_reads:
        err("  %d winners were read from a preferred (faster) disk; provenance kept, alt source in state."
            % alt_reads)
    if failures:
        err("Failures are listed in pull-errors.jsonl under the destination root.")
    if disk_full.is_set():
        err("FATAL: destination disk full - stopped early. Free space (or use a bigger"
            " archive disk) and re-run the same command; completed files are resumed.")
        return 3
    return 1 if failures else 0


# ---------------------------------------------------------------- finalize
def run_exiftool(images_dir):
    if not shutil.which("exiftool") or not os.path.isdir(images_dir):
        return {}, "exiftool missing or no images directory"
    cmd = ["exiftool", "-json", "-r", "-q", "-q",
           "-DateTimeOriginal", "-CreateDate", "-DateTimeDigitized", "-Make", "-Model",
           "-ImageWidth", "-ImageHeight", images_dir]
    p = subprocess.run(cmd, capture_output=True, text=True)
    out = {}
    try:
        for entry in json.loads(p.stdout or "[]"):
            key = entry.get("SourceFile")
            if key:
                out[key] = entry
    except json.JSONDecodeError:
        return {}, "exiftool produced unparseable output"
    return out, None


def ffprobe(video_file):
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_entries", "format=duration:format_tags=creation_time",
             "-show_entries", "stream=codec_name,codec_type,width,height",
             video_file], capture_output=True, text=True, timeout=120)
        d = json.loads(p.stdout or "{}")
    except Exception:
        return {}
    info = {}
    fmt = d.get("format", {})
    if "duration" in fmt:
        try:
            info["duration_s"] = float(fmt["duration"])
        except ValueError:
            pass
    ct = fmt.get("tags", {}).get("creation_time")
    if ct:
        info["exif_datetime"] = ct.replace("T", " ")[:19]
    for s in d.get("streams", []):
        if s.get("codec_type") == "video":
            info["codec"] = s.get("codec_name")
            info["width"], info["height"] = s.get("width"), s.get("height")
            break
    return info


def exif_date(entry):
    for key in ("DateTimeOriginal", "CreateDate", "DateTimeDigitized"):
        v = entry.get(key)
        m = EXIF_DATE_RE.match(v or "")
        if m:
            return "%s-%s-%s %s:%s" % m.groups()
    return None


def safe_move(src, dst_dir):
    os.makedirs(dst_dir, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(src))
    cand = os.path.join(dst_dir, os.path.basename(src))
    n = 2
    while os.path.exists(cand):
        cand = os.path.join(dst_dir, "%s~%d%s" % (stem, n, ext))
        n += 1
    shutil.move(src, cand)
    return cand


def cmd_finalize(args):
    state = load_state(args.state)
    if not state:
        err("ERROR: nothing in state file %r yet; run 'pull' first." % args.state)
        return 1

    # Handler per stage comes from mediatypes.cfg (same file the indexer used).
    stage_tools = load_stage_tools(args.cfg)
    exif = {}
    for stage, tool in sorted(stage_tools.items()):
        if tool != "exif":
            continue
        exif_s, warn = run_exiftool(os.path.join(args.dest, stage))
        if warn:
            err("WARN: %s (stage '%s'); its files stay in mtime folders." % (warn, stage))
        exif.update(exif_s)

    moved = kept = 0
    rows = []
    for r in state:
        dst = r["dst"]
        if not os.path.exists(dst):
            err("WARN: state references missing file %s (already moved?)" % dst)
            continue
        stage = r["stage"]
        tool = stage_tools.get(stage)
        if tool is None:
            err("WARN: stage '%s' not in config; treated as 'none' (no metadata pass)." % stage)
        meta = {}
        if tool == "exif":
            meta = exif.get(dst, {})
            d = exif_date(meta)
            if d:
                new_dst = safe_move(dst, os.path.join(args.dest, stage, d[:4], d[:7]))
                if new_dst != dst:
                    moved += 1
                dst = new_dst
            else:
                kept += 1
        elif tool == "video":
            meta = ffprobe(dst)
            if meta.get("exif_datetime"):
                d = meta["exif_datetime"]
                new_dst = safe_move(dst, os.path.join(args.dest, stage, d[:4], d[:7]))
                if new_dst != dst:
                    moved += 1
                dst = new_dst
            else:
                kept += 1
        else:
            kept += 1   # tool 'none' (or unknown): stays in its mtime folder

        rows.append((dst, stage, r["ext"], r["size"], r.get("sha256"), r.get("fp"),
                     r["src"], r["disk"],
                     r.get("mtime"), meta.get("DateTimeOriginal") or meta.get("exif_datetime"),
                     meta.get("Make"), meta.get("Model"), meta.get("ImageWidth") or meta.get("width"),
                     meta.get("ImageHeight") or meta.get("height"),
                     meta.get("duration_s"), meta.get("codec")))

    db = sqlite3.connect(args.db)
    db.execute("PRAGMA journal_mode=WAL")   # concurrent readers during finalize: no lock errors
    db.executescript("""
    CREATE TABLE IF NOT EXISTS files(
      dst TEXT PRIMARY KEY, stage TEXT, ext TEXT, size INTEGER, sha256 TEXT, fp TEXT,
      src TEXT, disk TEXT, mtime TEXT, taken TEXT,
      make TEXT, model TEXT, width INTEGER, height INTEGER,
      duration_s REAL, codec TEXT);
    CREATE TABLE IF NOT EXISTS duplicates(
      winner_disk TEXT, winner_src TEXT, dup_disk TEXT, dup_src TEXT,
      size INTEGER, sha256 TEXT, confirmed TEXT, same_name TEXT);
    CREATE INDEX IF NOT EXISTS idx_files_sha ON files(sha256);
    """)
    db.execute("DELETE FROM files")
    db.executemany("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    dup_csv = os.path.join(args.dest, "duplicates.csv")
    if os.path.exists(dup_csv):
        with open(dup_csv, newline="", encoding="utf-8") as f:
            dup_rows = [row + [""] * (8 - len(row)) for row in csv.reader(f)][1:]
        db.execute("DELETE FROM duplicates")
        db.executemany("INSERT INTO duplicates VALUES (?,?,?,?,?,?,?,?)", dup_rows)
    db.commit()
    # review v3.1: silent-truncation guard - every state entry must land in the db
    n_db = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    if n_db != len(rows):
        err("WARNING: %d state entries but %d db rows - destination collisions "
            "or state anomalies; investigate before trusting the index." % (len(rows), n_db))
    else:
        err("Index validation OK: %d state entries == %d db rows." % (len(rows), n_db))

    # human-friendly provenance: every archived file with its original disk
    # and full source path. Folder names often carry family context
    # ("Sommer 2009 Hvaler", "Mors kamera") that no EXIF field contains;
    # this CSV keeps it retrievable without opening a SQLite shell.
    prov_csv = os.path.join(args.dest, "provenance.csv")
    with open(prov_csv, "w", newline="", encoding="utf-8") as pf:
        w = csv.writer(pf)
        w.writerow(["dst", "disk", "src", "stage", "sha256"])
        for row in rows:
            w.writerow([row[0], row[7], row[6], row[1], row[4]])
    err("Wrote %s (%d provenance rows)." % (prov_csv, len(rows)))

    n_files = len(rows)
    n_dup = db.execute("SELECT COUNT(*) FROM duplicates").fetchone()[0]
    by_stage = {}
    for r in rows:
        by_stage[r[1]] = by_stage.get(r[1], 0) + 1
    db.close()

    err("Final index: %d files (%s), %d duplicate paths recorded."
        % (n_files, ", ".join("%s=%d" % kv for kv in sorted(by_stage.items())), n_dup))
    err("Reorganized by EXIF/date: %d moved into date folders, %d kept on mtime fallback." % (moved, kept))
    err("Index written to %s" % args.db)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("pull", help="pull unique files from a mounted SMB share")
    p.add_argument("--manifest", nargs="+", required=True,
                   help="manifest JSONL file(s) or glob pattern(s)")
    p.add_argument("--src-root", required=True,
                   help="directory containing the mounted Windows share(s); each disk is matched to its share by fingerprint")
    p.add_argument("--dest", required=True, help="destination root on the external disk")
    p.add_argument("--state", default="copied.jsonl", help="append-only state file (resume log)")
    p.add_argument("--allow-unmounted-dest", action="store_true",
                    help="permit --dest that is not a mount point (tests, small pilots)")
    p.add_argument("--threads", type=int, default=1,
                    help="parallel copy workers (measure with bench-pull.py first; 4 is a good default on wired gigabit)")
    p.add_argument("--prefer-disk", action="append", default=[], dest="prefer_disk",
                    help="disk labels in preference order (repeatable). When an identical copy of a winner lives on a preferred disk, read it from there instead (content is verified by hash against the manifest, so the archive result is identical)")
    p.add_argument("--allow-unconfirmed", action="store_true",
                   help="proceed even if some duplicate groups lack full-hash confirmation (marked fp-only)")

    p = sub.add_parser("finalize", help="EXIF reorganize + metadata + SQLite index")
    p.add_argument("--dest", required=True, help="destination root on the external disk")
    p.add_argument("--state", default="copied.jsonl", help="state file written by 'pull'")
    p.add_argument("--db", default="index.db", help="output SQLite index file (keep off exFAT)")
    p.add_argument("--cfg", default="mediatypes.cfg",
                   help="stage config shared with the Windows indexer (mediatypes.cfg)")

    args = ap.parse_args()
    sys.exit(cmd_pull(args) if args.cmd == "pull" else cmd_finalize(args))


if __name__ == "__main__":
    main()
