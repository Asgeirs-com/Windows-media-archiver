
# Windows Disk Migration Runbook

Move family photos and videos off old Windows hard disks onto a new external
exFAT harddisk, via a Linux machine, with a hash-verified, duplicate-free,
EXIF-organized result. Two tools: **diskindexer.exe** (Windows, C#) and
**diskpuller.py** (Linux, Python), plus one shared config: **mediatypes.cfg**.

```mermaid
flowchart LR
    A[Windows PC<br/>diskindexer.exe] -->|JSONL manifests<br/>one per stage| B[Linux box]
    B -->|SMB read-only pull<br/>dedup-aware| A
    B --> C[exFAT external disk<br/>one folder per stage]
    C --> D[exiftool + ffprobe<br/>on local copies]
    D --> E[index.db + duplicates.csv]
```

---

## 1. Configure what gets indexed: mediatypes.cfg

One text file decides which files count, on **both machines**. Each `[section]`
is a *stage* with its own manifest file and its own folder on the archive:

| Key | Meaning |
| --- | --- |
| `tool` | `exif` (photos: exiftool + date folders), `video` (ffprobe + date folders), or `none` (copied and indexed only, e.g. archives) |
| `extensions` | space-separated, no dot, case-insensitive; if two stages claim one, the first wins |

The default stages are chosen for securing family albums: **camera/phone
captures only**. Photos: JPG/JPEG, HEIC/HEIF (iPhone), camera RAW (CR2, NEF,
ARW, DNG...), TIFF (flatbed album scans). Clips: MOV (iPhone), AVI, MP4, AVCHD
(MTS/M2TS), DV/MOD/TOD (tape camcorders). Deliberately **not** indexed: PNG,
BMP, GIF, WebP, PSD (screenshots/exports) and MKV/WebM/FLV/VOB (downloaded or
ripped video).

- Want PNG back anyway? Add `png` to `[photos]`.
- Want archive analysis later? Remove the `;` in front of the `[archives]`
  section (zip/rar/7z) and re-index. It flows through the same pipeline with
  `tool = none`.
- **Keep the file identical on both machines**: Windows decides what to index
  with it, Linux decides how to handle each stage with it.

## 2. On the Windows PC: build and run the indexer

1. Save the C# source as `diskindexer.cs` and the config as `mediatypes.cfg`
   in a folder, e.g. `C:\Manifests`.
2. Open a **Command Prompt** (no Visual Studio, no installs needed) and compile:

   ```
   C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /r:System.Drawing.dll /out:diskindexer.exe diskindexer.cs
   ```

3. Run once per disk, from the folder containing `mediatypes.cfg`
   (enumeration is metadata-only: no files are opened, takes about a minute
   for ~85k files):

   ```
   diskindexer.exe D:\ C:\Manifests
   diskindexer.exe E:\ C:\Manifests
   ... one command per disk
   ```

4. When **all disks are enumerated**, attach them all and run the global
   resolve step **once** (this is where dedup happens, across every disk at
   once):

   ```
   diskindexer.exe --resolve C:\Manifests
   ```

   Three tiers, cheapest evidence first (see DESIGN.md), disks worked in
   PARALLEL (one worker thread per physical disk):
   - files whose size is unique **anywhere in the inventory** are never opened
   - global size-colliders get a 16 KB head fingerprint (files <= 16 KB are
     fully hashed for free by the same read); only (size + head) collisions
     get a 128 KB head+tail read
   - only files whose (size + fingerprint) still collides get a full SHA-256

   It prints per-disk statistics, reuses results from previous runs, and
   reports any disk that is not attached as **pending** (attach it, re-run).
   Interrupted? Ctrl+C is a clean checkpoint; re-run the same command.

What you get in `C:\Manifests`:

| File | Meaning |
| --- | --- |
| `manifest-<label>-<stage>.jsonl` | one per stage (photos/clips/...): path, size, mtime, fp, sha256 (when confirmed) |
| `resume-<label>.tsv` | resolve progress (fingerprints + hashes), enables crash-safe resume |
| `errors-<label>.txt` | any file or folder that could not be read (enumerate) |
| `resolve-errors.txt` | any file that could not be fingerprinted/hashed (resolve) |

- `<label>` is drive letter + NTFS volume serial (e.g. `D-4A1B2C3D`), so two
  disks that both used letter `D:` can never be mixed up. Each manifest's first
  line is a `_meta` header carrying the same identity.
- Only pull **after** resolve reports nothing pending and nothing unconfirmed:
  the puller refuses probable-but-unconfirmed duplicates by default
  (`--allow-unconfirmed` overrides, marked `fp-only` in the report).
- Everything not listed in `mediatypes.cfg` is ignored completely, as are
  `$RECYCLE.BIN`, junctions and system folders.
- Without `mediatypes.cfg` present, the indexer uses built-in defaults that
  match the config's default stages.

## 3. Share each disk read-only

On the Windows PC, for each disk: right-click the drive → **Properties** →
**Sharing** → **Advanced Sharing** → tick *Share this folder* → **Permissions** →
give your user **Read** only, and untick everything else. Note the share name
(one share per disk, e.g. `OldDiskD`).

## 4. On the Linux box: preparation (once)

```bash
sudo apt install cifs-utils exiftool ffmpeg exfatprogs python3
```

Format the external harddisk as **exFAT** (works on Linux, Mac and Windows):
replace `/dev/sdX` with the correct device, double-check with `lsblk` first!

```bash
sudo mkfs.exfat -L "MediaArchive" /dev/sdX1
```

Create a credentials file `/etc/smb.cred` (mode 600):

```
username=yourwindowsuser
password=yourwindowspassword
```

Create the working directories once and make them user-owned, so the pull
does not need sudo (pick one lane: either chown and run as user, or run every
tool with sudo - do not mix):

```bash
sudo mkdir -p /srv/manifests /srv/state
sudo chown -R $USER: /srv/manifests /srv/state
```

Copy the manifest files **and the same mediatypes.cfg** from the Windows PC
(scp as below, or a USB stick, or a temporarily shared folder - ~190 MB):

```bash
scp user@windows-pc:'C:/Manifests/manifest-*.jsonl' /srv/manifests/
scp user@windows-pc:'C:/Manifests/mediatypes.cfg' /srv/manifests/
```

Verify the copy before pulling - the line count must match the Windows side
exactly (records + one `_meta` header per manifest):

```bash
wc -l /srv/manifests/manifest-*.jsonl
```

## 5. Per disk: mount and pull

Easiest: mount **every** share of the Windows PC in one command
(needs `sudo apt install cifs-utils smbclient`, credentials in `/etc/smb.cred`):

```bash
sudo ./mount-shares.sh 192.168.x.y            # mounts all shares under /mnt/shares
```

The script discovers the share list itself, the desktop file manager's network
window cannot (modern Windows stopped answering legacy browse requests), and
skips administrative shares (`C$`, `IPC$`). Everything lands read-only under
`/mnt/shares/<sharename>`. Names don't matter: the puller identifies which
share is which disk by fingerprint (sample paths + exact sizes from the
manifest). Unmount afterwards with `sudo umount /mnt/shares/*`.

Manual equivalent for a single share:

```bash
sudo mkdir -p /mnt/shares/disk1
sudo mount -t cifs //192.168.x.y/OldDiskD /mnt/shares/disk1 \
  -o credentials=/etc/smb.cred,vers=3.0,uid=$USER,gid=$USER,ro
```

Optional, before the first pull: measure the real copy throughput with the
same workload (SMB read + archive write + hashing) and get a time estimate:

```bash
python3 puller/bench-pull.py --src-root /mnt/shares --dest /mnt/archive \
    --sample-gb 2 --total-gb 500
```

(Writes a `bench-tmp/` folder on the archive, deletes it afterwards; the
source is read-only. Note: resolve's stage-A rate is seek-bound and NOT a
copy estimate - only this measurement is.)

Two optional resolve modes worth knowing:

- Fingerprint-only (skip stage 3 entirely, no full-hash confirmation):
  `diskindexer.exe --resolve C:\Manifests --no-confirm` - manifests ship
  with p64 fingerprints, and the pull then requires `--allow-unconfirmed`.
  Stage 3 is the corruption census (it catches copies that disagree); skipping
  it trades that one-time check for roughly a day of hashing time.
- Ctrl+C during stage 3 is safe and achieves the same state: resolve stops
  after the current file, rewrites manifests with everything confirmed so far,
  and exits with "Unconfirmed: N groups" (exit code 1 is expected, not an error).

Then the pull, one command for every mounted disk at once. Thread count is
rig-dependent: this project's rig measured 100 files/min at --threads 4 and
150 files/min at --threads 8 (near-linear to 4, +50% from 4 to 8). Measure
yours with bench-pull.py before the big pull. If one disk reads much faster
than the others, add `--prefer-disk <label>` (repeatable, in order): winners
that have an identical copy on a preferred disk are read from there instead -
the archive result is identical (verified against the manifest hash), the
winner's provenance is kept, and the actual read source is recorded in the
state file (alt_disk/alt_src):

```bash
mkdir -p /mnt/archive            # external exFAT disk, auto-mounted or mount it
python3 diskpuller.py pull \
  --manifest '/srv/manifests/manifest-*.jsonl' \
  --src-root /mnt/shares \
  --dest /mnt/archive \
  --state /srv/state/copied.jsonl \
  --threads 8
```

(`--threads` defaults to 1 = the old sequential behaviour. The 8 above is this
project's measured optimum; find yours with bench-pull.py as shown.)

The puller prints the mapping it found (`Disk D-4A1B2C3D -> /mnt/shares/disk1`)
before copying starts; a disk whose share is not mounted is skipped with a
clear error, the rest still pull.

What happens:

- Each manifest is self-describing: its first line is a `_meta` header with the
  disk label, drive letter, scan time and stage.
- Duplicates are resolved **before** anything is pulled (winner = shortest
  original path), also **across disks**. Duplicate bytes never cross the network.
- Each file is streamed while a SHA-256 is computed inline; size is always
  verified, the hash too whenever the manifest has one.
- Files land under `/mnt/archive/<stage>/<year>/<year-month>/` using the
  file's mtime, written to a `.part` name and atomically renamed, so a crash
  never leaves a fake complete copy.
- Interrupted? Re-run the same command: already-copied files are skipped.
- A file that already exists from an earlier disk (same hash) is not copied
  again, and is recorded in `duplicates.csv` instead.

After the last disk: unmount, and give the disks a rest.

## 6. Finalize: EXIF-date folders, metadata, index

```bash
python3 diskpuller.py finalize \
  --dest /mnt/archive \
  --state /srv/state/copied.jsonl \
  --db /srv/index.db \
  --cfg /srv/manifests/mediatypes.cfg
```

- `exiftool` reads the local photos (fast, no network): files move into folders
  by their **EXIF date**; those without usable EXIF stay in their mtime folder
  (shown as `kept` in the summary).
- `ffprobe` extracts codec, resolution, duration and creation time for clips;
  clips without a creation date stay on mtime folders.
- Stages with `tool = none` (archives) are indexed as-is.
- Keep `index.db` on the Linux machine's own disk, not on the exFAT drive.

Result on the external disk:

```
MediaArchive/
  photos/2011/2011-07/IMG_4821.JPG
  clips/2014/2014-03/holiday.mov
  archives/2015/2015-01/backup.zip        ← only if you enabled [archives]
  duplicates.csv        ← every discarded duplicate path, and what won
  pull-errors.jsonl     ← every file that failed, with the reason
```

Useful index queries:

```sql
SELECT count(*) FROM files;                          -- total media kept
SELECT sum(size)/1e9 FROM files;                      -- GB on disk
SELECT * FROM files WHERE stage='photos' AND taken LIKE '2009%';
SELECT dup_src FROM duplicates WHERE sha256 = (SELECT sha256 FROM files WHERE dst LIKE '%IMG_4821%');
```

## 7. Merging a locally mounted disk (e.g. an old NTFS partition)

An old disk plugged straight into the Linux box needs no Windows machine and
no porting: `puller/localindex.py` enumerates it into the same manifest
format the puller already understands, and the normal pull command does the
rest. Ordering matters: run this AFTER the pulls that fill the state file
(photos, clips), so NTFS files whose content is already archived are
recognized and never pulled again.

```bash
# 1. find and mount the partition read-only (we only ever read source disks)
lsblk -o NAME,FSTYPE,UUID,LABEL
sudo mkdir -p /mnt/ntfs
sudo mount -o ro /dev/sdXn /mnt/ntfs

# 1b. already mounted (e.g. auto-mounted under /media)? Skip the mount: ANY
#     existing mount point works as --root. For the read-only guarantee on an
#     old disk, remount it in place:  sudo mount -o remount,ro /media/<mount>
#     For the pull, --src-root is the PARENT of the mount (/media/$USER for
#     desktop auto-mounts) - share matching probes its immediate subdirs.

# 2. pick the label: one letter + 8 hex of the NTFS UUID, unique in the project
#    (e.g. UUID A6DF-1B2C -> label M-A6DF1B2C)

# 3. enumerate + fingerprint; archive duplicates go to the main report
python3 puller/localindex.py --root /mnt/ntfs --label M-A6DF1B2C \
    --out /srv/manifests-ntfs --state /srv/state/copied.jsonl \
    --cfg mediatypes.cfg --duplicates /mnt/archive/duplicates.csv --threads 2

# 4. review the summary (files, hashed colliders, GB already archived), then pull;
#    --src-root is the PARENT of the mount - share matching probes it
python3 puller/diskpuller.py pull \
    --manifest '/srv/manifests-ntfs/manifest-*.jsonl' \
    --src-root /mnt --dest /mnt/archive --state /srv/state/copied.jsonl \
    --threads 8 --allow-unconfirmed
```

Every colliding file gets a full sha256, so its copy is verified
byte-for-byte; unique-size files cannot be duplicates of anything and are
archived directly. Covered by T8 (`tests/t8-localindex-test.py`).

## 8. Troubleshooting

- **"SHA-256 mismatch"** in `pull-errors.jsonl`: the source changed between
  index and pull (or a flaky disk). Re-run the indexer for that disk, then pull
  again.
- **Mount fails with `vers=3.0`**: the share name or firewall is wrong; Windows
  10 supports SMB3, so it is not the protocol.
- **Read errors on the Windows side** (`errors-*.txt` growing, disk clicking):
  stop. That disk gets the `ddrescue` treatment first, from a live Linux USB.
- **A stage is missing on the Linux side** (`WARN: stage '...' not in config`):
  the Linux `mediatypes.cfg` differs from the Windows one; copy it over.
- **exFAT**: no journal, always eject/unmount cleanly before unplugging.
- **Resolve was closed mid-rewrite** (collision-report shows a large
  "no fingerprint yet" although stages A/B completed): the manifests are
  half-updated. Re-run `--resolve [--no-confirm]`: every fingerprint is
  reused from the resume files, stage A finishes in minutes, and all
  manifests get a clean full rewrite.
- **collision-report's "archive now" is a floor**, not the total: it counts
  unique-size files plus duplicate-group winners, but not colliders that
  proved unique (singleton fingerprints). Budget the archive disk with
  headroom above the projection.
- **Ctrl+C on the Linux pull** kills the process outright (no handler), but
  it is crash-safe: state is appended per completed file and copies are
  renamed atomically. Re-run the same command - completed files are skipped
  ("skipped (already present)" in the final summary; the "copied N" progress
  counter only counts new copies this run). `wc -l <state>` shows true
  cumulative progress. For long pulls, run detached (`tmux` or `nohup`).
- **"Permission denied" writing to /srv/**: see the ownership note in
  section 4 - chown once and run as user, or run everything with sudo.
- **Pulled into a bare /mnt/archive after a reboot**: the archive disk does NOT
  remount by itself; the pull then fills a plain directory on the SYSTEM
  disk (symptoms: "No space left on device" on tiny files, root filesystem
  at 100%). The puller now refuses non-mounted --dest (exit 2). Fix: mount
  the archive disk, move the stray data into it at the same paths (state
  entries stay true), then re-run the pull to resume. Check with:
  `findmnt /mnt/archive`.

## 9. Cloud backup and overflow (Jottacloud via rclone)

The archive is the source of truth; the cloud is its off-site second copy.
One-way only (`rclone copy`, never bisync: nothing ever flows back).

Setup (once):

```bash
sudo apt install rclone
rclone config        # new remote -> name: jotta -> type: jottacloud
                     # follow the device-auth flow; rclone replaces Jotta's own CLI
rclone lsd jotta:
```

Prepare deduplicated uploads - skips content already in the cloud from ANY
backup era (global MD5 match, not path match) and duplicates across sources
(earlier sources win: archive first, raw disks into their own `inbox/`):

```bash
python3 puller/cloudsync.py \
    --remote jotta:MediaArchive \
    --source /mnt/archive \
    --source "/run/media/$USER/<ntfs-mount>/Documents and Settings:inbox/M-<label>" \
    --out /srv/state/cloud --cfg mediatypes.cfg --threads 4
```

Then run the printed `rclone copy ... --files-from ...` commands, under tmux
(1.4 TB over a home uplink takes days; `--bwlimit 8M` throttles it while you
use the connection). Interrupted uploads resume by re-running the command.

- `--checksum` + Jottacloud's MD5: every upload is verified end to end.
- To skip content that already exists ANYWHERE in the Jotta account (old
  backup eras under other folders), add: `--dedup-remote jotta:` - the MD5
  listing then covers the whole account while uploads still go to
  `MediaArchive`. The `already-in-cloud.csv` then shows the old remote path
  each skipped file already lives at.
- `already-in-cloud.csv` and `local-duplicates.csv` in `--out` are the audit
  trail of everything skipped, and where the cloud copy already had it.
- MD5s are cached (`md5.cache`): re-running cloudsync after new pulls costs
  almost nothing.
- A full archive disk does not block this: photos go up first (the priority),
  and overflow sources upload into `inbox/` subfolders. But treat the cloud
  as a backup, not the archive: plan a bigger local disk to finish the
  clips and NTFS pulls, then finalize.
- If you finalize later (EXIF-date reorganization), already-uploaded cloud
  copies keep their uploaded layout; cloudsync skips re-uploading them

## 10. Accessing Jottacloud mobile-app photos from rclone

Photos uploaded by the Jotta mobile app are INVISIBLE to a default rclone
remote - the account walk only sees the Archive area. They are not hidden
and not lost: they live under a different mountpoint of the built-in device.
Discovered by experiment, Dec 2026:

The storage model (matters before anything else):

- The web UI shows three areas: Sync, Backup, Archive.
- A default rclone remote is `device=Jotta, mountpoint=Archive` - it sees
  ONLY the Archive area, which is why a full account walk can show a
  nearly empty account while the web timeline shows thousands of photos.
- The built-in `Jotta` device exposes these mountpoints:
  `Archive, Photos, Shared, Sync`.
- Mobile-app photo backups live under mountpoint **Photos**, organized as
  year folders (2021/, 2022/, ...). The web photo timeline aggregates
  images from all areas, which is what makes the photos look "somewhere"
  without revealing where.
- Old desktop clients register as separate devices in the config prompt.
  Removing a stale device does NOT affect the Photos area; a removed
  device's own files go to Trash for 30 days - check Trash before assuming
  anything was lost.

Step by step (once, all read-only against the cloud):

```bash
rclone config
#  n) new remote
#  name: jottaphone
#  type: jottacloud
#  "Use a non-standard device/mountpoint?" -> y    # default (n) is Archive-only!
#  config_device      -> Jotta     (the built-in device)
#  config_mountpoint  -> Photos    (the mobile timeline; listed as option 2)
rclone lsd jottaphone:          # year folders: 2021, 2022, ...
```

Zero-download inventory and overlap audit against the local archive:

```bash
rclone lsf jottaphone: --recursive --files-only --hash MD5 \
    > /srv/state/cloud/phone-md5.txt
wc -l /srv/state/cloud/phone-md5.txt

python3 - <<'EOF'
phone = {}
for line in open("/srv/state/cloud/phone-md5.txt", encoding="utf-8"):
    if ";" in line:
        h, p = line.strip().split(";", 1)
        phone[h] = p
arch = set()
for line in open("/srv/state/cloud/md5.cache", encoding="utf-8"):
    parts = line.rstrip("\n").split("\t")
    if len(parts) == 4:
        arch.add(parts[3])
overlap = [h for h in phone if h in arch]
print("phone photos in cloud:", len(phone))
print("local archive md5s:", len(arch))
print("ALREADY IN ARCHIVE:", len(overlap))
print("unique to the phone:", len(phone) - len(overlap))
EOF
```

The last two numbers decide the plan: heavy overlap means ingestion is
cheap; light overlap means the phone is a genuinely new photo source.

AUDIT RESULT (Dec 25, this account): 40,399 files / 529.9 GB;
5,377 already archived (13%); 35,022 unique (87%). The 13 MB/file average
means the timeline includes VIDEOS, not only photos.

Two mountpoint quirks to know (cost hours to find, seconds to read):

- `lsf --recursive` from the ROOT of the Photos mountpoint returns
  NOTHING (limited-support mountpoint). Per-month listing works:
  `rclone lsjson jottaphone:YYYY/MM --recursive --hash` serves files
  WITH MD5s. `lsf --hash` shows no hashes on this mountpoint; use lsjson.
- The inventory loop therefore walks months explicitly (72 lsjson calls,
  a few minutes, zero downloads).

Cloud-safety consequence (important): the phone files are ALREADY
off-site in Jotta's Photos area. Ingestion is about the LOCAL archive
copy; re-uploading them into MediaArchive adds no safety, only a
unified tree. If that unified tree is ever wanted, extend cloudsync
with `--dedup-md5-file <file>` (read MD5s from the audit listing)
instead of re-uploading 530 GB.

The Sync area (remote `jottasync`, mountpoint option 4 - standard, root
recursion works): 2,100 files / 2,103 listed (a few without MD5), in
DCIM/ (an old phone's camera roll) and Podcasts/. AUDIT (Dec 25):
DCIM = 1,263 files, ZERO overlap with the archive, 1,263 unique - a
small standalone treasure, ingest the same read-only way whenever
convenient. The 654 already-archived matches all sit OUTSIDE DCIM
(check what those non-DCIM, non-Podcast files are before deciding
they matter). Podcasts = audio, out of the project's media scope.

HOUSE RULE for this Jotta account (learned the hard way, Dec 25):
- `lsf --hash` NEVER surfaces MD5s on ANY mountpoint here; parse zeros
  from its output are a parse artifact, not an empty source.
  `lsjson <path> --recursive --hash` ALWAYS serves MD5s. Use lsjson
  for every audit/inventory on this account.
- Root recursion: works on Sync; returns NOTHING on Photos (walk
  per-month there).
- Remotes: jotta=Archive, jottaphone=Photos (YYYY/MM/DD tree),
  jottasync=Sync. Shared (area others shared TO you) unmapped, one
  config value away.

Ingestion (planned; same flow as any other disk, winners-only download):

```bash
mkdir -p /mnt/jottaphone
rclone mount jottaphone: /mnt/jottaphone --read-only --daemon
python3 puller/localindex.py index /mnt/jottaphone M-JOTTAPHONE --cfg mediatypes.cfg
python3 puller/diskpuller.py pull /mnt/jottaphone M-JOTTAPHONE ...   # see section 7
```

The collider dedups against the archive by content, so only photos that
are genuinely new are downloaded, and they land in the EXIF-dated archive
tree like any other source.

Cautions:

- `rclone config` prints live OAuth tokens; never paste the config block
  into tickets, forums, or chats.
- Do not copy rclone configs between machines: Jotta's token-family
  reuse detection invalidates the family on both machines. Extra remotes
  on the SAME machine (like jottaphone next to jotta) are fine.
- Nothing here disturbs the phone: its backup keeps running untouched.

## 14. The workspace: one folder, one setup (GUI 3.0+)

Everything the project produces lives in ONE workspace folder, so
nothing is configured twice and a backup disk carries it all:

```
<workspace>/            e.g. on the big backup disk or any machine
  workspace.json        archive location, rclone remote, registry
  config/mediatypes.cfg
  manifests/            all scans
  state/copied.jsonl    pull state
  index/index.db        the catalog (finalize)
  reports/              cloudsync lists + audits
  software/             (optional, "make self-contained")
  archive/              media archive (or an external path in workspace.json)
```

Setup, one action: Create workspace in the GUI, or from the shell:

```bash
python3 gui/mediaarchiver-gui.py --init /path/to/workspace
```

The GUI's Pipeline tab then follows the five steps with status
chips; every path derives from the workspace root. Earlier
scattered layouts (/srv/manifests, /srv/state, ...) are
deprecated - keep one root per collection.

## 13. The GUI (gui/mediaarchiver-gui.py, loopback-only web client)

Shell scripting is not human friendly; the GUI is a thin client over
the same CLIs (they remain scriptable - the GUI is never the only
interface).

```bash
python3 gui/mediaarchiver-gui.py          # opens http://127.0.0.1:8765
```

- RUN tab: set the tool paths once (saved locally), then run scan /
  resolve / pull / finalize / cloudsync from forms with live output.
  Commands are assembled server-side from whitelisted tools - the
  browser never sends executables.
- BROWSE tab: point it at a manifests dir; filter by disk, stage,
  name, EXIF presence, metadata blocks; click a photo to preview it
  from its source disk (needs the source attached on THIS machine).
- ASSIST tab: with MISTRAL_API_KEY set, the assistant proposes the
  exact invocation; you review the filled form and press Run.
  Without a key it shows local help. It proposes; you confirm.
- SECURITY: binds 127.0.0.1 only - never port-forward or expose it.
  Cross-origin requests are refused (a remote web page cannot drive
  the GUI via CSRF); credential-looking values are redacted from the
  output console; /raw enforces path containment.
  Destructive D-stage operations (cloud delete, trash purge) are NOT
  in the GUI v1: they stay CLI-run, report-first.

## 12. The delete list: cloud trash as a negative reference (cloudsync 1.4)

Deleted-in-cloud media must never be re-pushed from any source. The
cloud trash is harvested into a delete-block set that every harvest
honors, on every machine.

One-time setup - discover the trash mountpoint on the account
(same ladder as the Photos mountpoint):

```bash
rclone config          # new remote: jottatrash, type jottacloud,
                       # "non-standard device/mountpoint?" -> y
                       # device: Jotta; mountpoint: pick the trash
                       # option from the prompt's own list (try it)
rclone lsf jottatrash: --files-only | head        # does it list?
rclone lsjson jottatrash: --recursive --hash | head -5   # house rule
```

If the trash is not reachable as a mountpoint, harvest its MD5s by
whatever path works and save them as trash-md5.txt (format
"md5<TAB>path<TAB>0") - the mechanism accepts any project format.

Harvest and skip (add to ANY cloudsync run, including new-disk ones):

```bash
python3 cloudsync.py --remote jotta:MediaArchive \
    --source "<disk>:inbox/M-<label>" \
    --md5-remote jotta:MediaArchive/.md5-registry \
    --trash-remote jottatrash: \
    --out <dir> --cfg mediatypes.cfg --threads 4
```

- Matching files are skipped and recorded in skipped-as-trash.csv
  (never uploaded). The set is saved to trash-md5.txt in --out.
- SHARE the list: rclone copy trash-md5.txt to the .md5-registry -
  every machine then honors the same deletions via --md5-remote.
- Re-run the harvest after deleting new batches in the web UI; the
  set only grows. rclone cloud deletions also land in trash, so
  their MD5s join automatically.

LOCAL archive delete report (files whose content is in cloud trash):

```bash
python3 cloudsync.py --remote jotta:MediaArchive \
    --source "/mnt/archive:REPORT-ONLY" --trash-remote jottatrash: \
    --out ~/trashreport --cfg mediatypes.cfg --threads 4
# review ~/trashreport/skipped-as-trash.csv = the local delete list.
# Deleting from the local archive stays a HUMAN decision - the CSV
# is a report, and future uploads of those files are blocked either
# way once the set is in place.
```

## 11. Cloud-syncing a disk on ANOTHER Linux machine (cloudsync is portable)

When a media disk lives in a different machine (e.g. a 4 TB disk with
new + duplicate images found on another Linux box), the cloud itself is
the dedup reference: everything already uploaded sits under
jotta:MediaArchive, so cloudsync on that machine skips all duplicates
without copying any local cache. cloudsync is stdlib-only Python; the
remote listing method (lsf --hash on the Archive mountpoint) is verified
to serve MD5s on this account.

On the OTHER machine:

```bash
sudo apt install rclone            # python3 is present on any modern distro
rclone config                      # n) new remote -> name: jotta
                                   # type: jottacloud; answer n (default) to
                                   # "non-standard device/mountpoint" ->
                                   # Archive mountpoint, exactly right.
                                   # DO NOT copy rclone.conf from the other
                                   # machine: Jotta token-family reuse
                                   # detection breaks BOTH machines.
wget -O cloudsync.py  https://raw.githubusercontent.com/Asgeirs-com/Windows-media-archiver/main/puller/cloudsync.py
wget -O mediatypes.cfg https://raw.githubusercontent.com/Asgeirs-com/Windows-media-archiver/main/mediatypes.cfg

lsblk -o NAME,SIZE,UUID,MOUNTPOINTS     # identify the disk; note the UUID
sudo mount -o remount,ro <mountpoint>    # fragile-disk rule: read-only

mkdir -p ~/cloud4t && cd ~/cloud4t
python3 cloudsync.py \
    --remote jotta:MediaArchive \
    --source "/media/<user>/<mount>:inbox/M-<label>" \
    --md5-file phone-md5.txt --md5-file sync-md5.txt \
    --out ~/cloud4t --cfg mediatypes.cfg --threads 4
# label = one letter + 8 hex of the disk UUID (same convention as always)
```

The `--md5-file` flags (cloudsync 1.1+) close the mountpoint gap: the
MediaArchive listing cannot see the Photos (phone trove) or Sync (DCIM)
mountpoints, but their MD5s were captured in the audit files. Copy
`phone-md5.txt` and `sync-md5.txt` from the Lubuntu box (plain text,
a few MB) to the other machine first; cloudsync then skips any disk
file whose content already lives in those areas, and the audit CSV
records the skip as `md5-file:<name>`. The files tolerate all project
formats (lsf, audit listings, md5.cache), so a reference cache from
another machine works too.

Central registry (cloudsync 1.2+, for harvesting from ANY machine):
push the reference files to the cloud ONCE from a machine that has
them, then every future machine pulls its own dedup references:

```bash
# once, on a machine holding the audit files:
rclone copy /srv/state/cloud/phone-md5.txt jotta:MediaArchive/.md5-registry/
rclone copy /srv/state/cloud/sync-md5.txt  jotta:MediaArchive/.md5-registry/

# then, on ANY machine:
python3 cloudsync.py --remote jotta:MediaArchive \
    --source "<disk-mount>:inbox/M-<label>" \
    --md5-remote jotta:MediaArchive/.md5-registry \
    --out <dir> --cfg mediatypes.cfg --threads 4
```

No manual file copying between machines; --md5-file remains for
ad-hoc local sets. A registry is DOWNLOADED and parsed, never
listed - an lsf listing would return the MD5 of the registry text
file itself, not the hashes inside it. Re-upload the registry when
new blind-spot areas are audited. A missing --md5-remote path is a
warning, not an error, so a stale command still harvests safely.

Then run the printed rclone copy commands under tmux. Caveats:

- The first step downloads the remote MD5 listing (~300k files) once;
  minutes, no content. Local hashing of the disk follows.
- Sequence uploads between machines: two parallel uploads share the
  150 Mbit uplink. Finish one machine's queue before starting the next.
- Archive-side clips are not yet in the cloud (photos-only era), so clip
  duplicates between this disk and local-only archive clips will upload
  as "new". Harmless: they dedup at the archive-merge stage later.
- Rerunning cloudsync costs almost nothing (its own local md5.cache);
  a zero-transfer rerun of the upload command is the completion proof.
- Winners still need to reach the Lubuntu archive eventually (rsync the
  unique list over, or attach the disk when possible). The cloud copy is
  the safety net, not the archive - same rule as always.
  (content dedup), so the cloud stays a content backup, not a layout mirror.
