
// diskindexer.cs — Windows-side media disk indexer (config-driven stages).
//
// Two modes:
//
//   1. Enumerate:  diskindexer.exe D:\ C:\Manifests [label] [cfgPath]
//      Walks the disk, records metadata ONLY (paths, sizes, mtimes). Zero file
//      reads. Fast: about a minute for ~85k files. Produces manifest-<label>-<stage>.jsonl.
//
//   2. Resolve:    diskindexer.exe --resolve C:\Manifests
//      Global dedup resolution across ALL enumerated disks (attach them first):
//        tier 1: finds global size collisions across every manifest
//        tier 2, stage A: a 16KB head fingerprint of every collider (ONE seek per
//                file; files <= 16KB get their full SHA-256 for free). Disks are
//                fingerprinted in PARALLEL: one worker thread per disk, since
//                each disk is an independent spindle.
//        tier 2, stage B: a 128KB head+tail fingerprint, only for files whose
//                (size + head) still collides with another file.
//        tier 3: full SHA-256, but only for files whose (size + fingerprint)
//                still collides => probable duplicates only.
//      Rewrites manifests with fp/sha256 filled in and prints per-disk dup stats.
//      Interrupt-safe: progress appended to resume-<label>.tsv; re-run to continue.
//
// Rationale: duplicates live ACROSS disks, so dedup decisions must use the global
// inventory; and full hashing is the expensive last resort, gated behind cheap
// evidence. Filename is a REPORT signal only (renames are common), never a
// matching criterion. See DESIGN.md (three-tier dedup).
//
// Stage definitions come from mediatypes.cfg — the same file the Linux puller
// uses. Without it, built-in defaults apply: [photos] (jpg/heic/raw/tiff, exif)
// and [clips] (camera video formats, video). Screenshots/exports (png, gif,
// webp, bmp, psd) and downloaded video (mkv, webm, flv, vob) are not indexed.
//
// Design rules:
//  - Never crashes on a single bad file; errors are recorded per file and the scan continues.
//  - Crash-resumable: resolve progress is appended to a resume file; re-running skips done work.
//  - Paths stored relative to the disk root (backslash-separated), UTF-8, long-path safe.
//  - Zero install: compiles with the C# compiler that ships with Windows (.NET Framework).
//
// Build:  C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /out:diskindexer.exe diskindexer.cs

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;

namespace DiskIndexer
{
    internal class Rec
    {
        public string RelPath;
        public string Ext;
        public string StageName;
        public long Size;
        public string Mtime;   // ISO-8601 UTC
        public string Fp;      // fingerprint: "sha256:<hex>" (fully hashed) | "p64:<hex>" (head+tail 64KB) | null (untouched)
        public string Sha256;  // full content hash, null until confirmed
        public string Md5;    // cloud-tier content key (Jotta serves MD5); null unless fully hashed by 1.7+
        public string Phash;   // dHash (64-bit hex, GDI+ decode); images only; null otherwise
        public string ExifDate; // original capture date (ISO); null if absent or undecodable
        public string Make;    // camera make; null if absent
        public string Model;   // camera model; null if absent
        public string Blocks;  // metadata-block census: E=EXIF X=XMP I=IPTC; "-" = scanned, none found; null = unscanned
        public string Err;     // null if ok
    }

    internal class StageDef
    {
        public string Name;
        public string Tool;                       // exif | video | none
        public HashSet<string> Exts;              // lowercase, no dot
    }

    internal static class Program
    {
        static List<StageDef> _stages = new List<StageDef>();
        static Dictionary<string, string> _extToStage = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        // 1.8: raster extensions GDI+ can decode (dHash target set); camera RAW/HEIC fall through to null
        static readonly HashSet<string> _imgExts = new HashSet<string>(StringComparer.Ordinal)
            { "jpg", "jpeg", "tif", "tiff", "bmp" };
        // 1.8: per-folder thumbnail stores / photo-app metadata recorded during enumeration (decision 25)
        static List<string> _harvestList;

        static bool IsThumbStore(string name)
        {
            string n = name.ToLowerInvariant();
            return n == "thumbs.db" || n == "picasa.ini" || n == ".picasa.ini";
        }
        static readonly List<string> _errors = new List<string>();
        static long _bytesHashed = 0;
        static volatile bool _abort = false;
        static bool _noConfirm = false;   // --resolve --no-confirm: skip stage 3, ship fp-only manifests
        static object _printLock = new object();
        static object _errLock = new object();

        static void P(string s) { lock (_printLock) Console.WriteLine(s); }   // thread-safe console
        static void E(string s) { lock (_errLock) _errors.Add(s); }           // thread-safe error list

        // Skipped anywhere in the tree (system junk / app data, not user media).
        static readonly HashSet<string> SkipDirs = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            "$RECYCLE.BIN", "System Volume Information", "Windows", "Program Files",
            "Program Files (x86)", "ProgramData", "AppData", "Windows.old", "$WinREAgent",
            "Config.Msi", "PerfLogs", "defaultuser0", "MSOCache", "OneDriveTemp"
        };
        // SHA-256 of zero bytes: all empty files are trivially identical, never read them.
        const string EmptySha256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";

        #region Win32
        // NOTE: FILETIME is two 32-bit words (4-byte aligned), NOT a 64-bit long.
        // Declaring these as long inserts padding, shifts every following field by
        // 4 bytes, garbles filenames, hides "." and "..", and causes infinite
        // recursion (StackOverflowException). Found by test T2.
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        struct WIN32_FIND_DATA
        {
            public uint dwFileAttributes;
            public uint ftCreationTimeLow;
            public uint ftCreationTimeHigh;
            public uint ftLastAccessTimeLow;
            public uint ftLastAccessTimeHigh;
            public uint ftLastWriteTimeLow;
            public uint ftLastWriteTimeHigh;
            public uint nFileSizeHigh;
            public uint nFileSizeLow;
            public uint dwReserved0;
            public uint dwReserved1;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string cFileName;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 14)] public string cAlternateFileName;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern IntPtr FindFirstFileEx(string lpFileName, int fInfoLevelId,
            out WIN32_FIND_DATA lpFindFileData, int fSearchOp, IntPtr lpSearchFilter, int dwAdditionalFlags);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool FindNextFile(IntPtr hFindFile, out WIN32_FIND_DATA lpFindFileData);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool FindClose(IntPtr hFindFile);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool GetVolumeInformation(string lpRootPathName, StringBuilder lpVolumeNameBuffer,
            int nVolumeNameSize, out uint lpVolumeSerialNumber, out uint lpMaximumComponentLength,
            out uint lpFileSystemFlags, StringBuilder lpFileSystemNameBuffer, int nFileSystemNameSize);

        static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);
        const int FindExInfoBasic = 0;
        const int FindExSearchNameMatch = 0;
        const int FIND_FIRST_EX_LARGE_FETCH = 2;
        const uint FILE_ATTRIBUTE_DIRECTORY = 0x10;
        const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x400;
        const int ERROR_NO_MORE_FILES = 18;
        #endregion

        // Bump on every behavior change; tests assert this so exe/test skew is caught.
        const string Version = "1.8 (2026-12-27)";

        static int Main(string[] args)
        {
            Console.WriteLine("diskindexer " + Version);
            // ---- resolve mode: global dedup resolution across all manifests ----
            if (args.Length >= 1 && args[0] == "--resolve")
            {
                if (args.Length < 2)
                {
                    Console.WriteLine("usage: diskindexer.exe --resolve <manifestsDir> [--no-confirm]");
                    return 2;
                }
                _noConfirm = args.Length >= 3 && args[2] == "--no-confirm";
                return ResolveMain(args[1]);
            }

            if (args.Length < 2)
            {
                Console.WriteLine("usage: diskindexer.exe <rootPath> <outDir> [label] [cfgPath]");
                Console.WriteLine("       diskindexer.exe --resolve <outDir>   (after all disks are enumerated)");
                Console.WriteLine("  e.g.  diskindexer.exe D:\\ C:\\Manifests");
                return 2;
            }

            string root = Path.GetFullPath(args[0]).TrimEnd('\\');
            string outDir = args[1];
            string userLabel = args.Length >= 3 ? args[2] : null;
            string cfgPath = args.Length >= 4 ? args[3] : FindCfg();
            Directory.CreateDirectory(outDir);

            // Graceful Ctrl+C: stop after the current item, write partial manifests,
            // keep resume state. Re-running the same command continues where it stopped.
            Console.CancelKeyPress += delegate(object s, ConsoleCancelEventArgs e)
            {
                e.Cancel = true;   // no hard kill: we stop cleanly ourselves
                _abort = true;
                Console.WriteLine();
                Console.WriteLine("      Ctrl+C received: stopping after the current item (a large file can take a moment) ...");
            };

            // ---------- Load stage definitions ----------
            _stages = LoadConfig(cfgPath);
            if (_stages.Count == 0)
            {
                Console.Error.WriteLine("ERROR: no usable stages in config " + cfgPath);
                return 2;
            }
            foreach (StageDef sd in _stages)
            {
                foreach (string e in sd.Exts)
                {
                    if (!_extToStage.ContainsKey(e)) _extToStage[e] = sd.Name;  // first stage wins
                }
                Console.WriteLine("Stage [{0}] tool={1}, {2} extensions", sd.Name, sd.Tool, sd.Exts.Count);
            }

            // ---------- Volume identity ----------
            string label;
            try
            {
                uint serial, maxComponent, fsFlags;
                StringBuilder dummy = new StringBuilder(260);
                if (GetVolumeInformation(root + "\\", dummy, 260, out serial,
                        out maxComponent, out fsFlags, null, 0) && serial != 0)
                    label = root.Substring(0, 1) + "-" + serial.ToString("X8");
                else
                    label = root.Substring(0, 1) + "-NOSERIAL-" + DateTime.Now.ToString("yyyyMMddHHmmss");
            }
            catch { label = root.Substring(0, 1) + "-NOSERIAL-" + DateTime.Now.ToString("yyyyMMddHHmmss"); }
            if (!string.IsNullOrEmpty(userLabel)) label = userLabel;   // manual override wins
            Console.WriteLine("Disk label: " + label + "  (identify the disk and its share by this)");

            string errorPath = Path.Combine(outDir, "errors-" + label + ".txt");

            // ---------- Phase 1: enumerate (metadata only, zero file reads) ----------
            Console.WriteLine("[1/1] Enumerating " + root + " ...");
            List<Rec> recs = new List<Rec>();
            _harvestList = new List<string>();
            Walk("\\\\?\\" + root, "", recs);
            Dictionary<string, long> stageCount = new Dictionary<string, long>();
            foreach (Rec r in recs)
            {
                long c;
                stageCount.TryGetValue(r.StageName, out c);
                stageCount[r.StageName] = c + 1;
            }
            foreach (StageDef sd in _stages)
            {
                long c;
                stageCount.TryGetValue(sd.Name, out c);
                Console.WriteLine("      {0}: {1} files", sd.Name, c);
            }

            // ---------- No hashing in enumerate mode ----------
            // Dedup decisions need the GLOBAL inventory across all disks (a file
            // unique on its own disk may duplicate one on another). Run:
            //     diskindexer.exe --resolve <outDir>
            // once every disk has been enumerated with all disks attached.
            if (_harvestList.Count > 0)
            {
                string thumbsPath = Path.Combine(outDir, "thumbs-" + label + ".txt");
                File.WriteAllLines(thumbsPath, _harvestList.ToArray(), new UTF8Encoding(false));
                Console.WriteLine("      Thumbnail stores recorded: {0} entries -> {1} (copy these read-only during the pull)",
                    _harvestList.Count, Path.GetFileName(thumbsPath));
            }
            Console.WriteLine("      Metadata only: no files read. Next step:  diskindexer.exe --resolve " + outDir);

            // ---------- Write one manifest per stage (full rewrite each run) ----------
            foreach (StageDef sd in _stages)
            {
                string manifest = Path.Combine(outDir, "manifest-" + label + "-" + sd.Name + ".jsonl");
                // Self-describing header line: disk label, drive letter, root, stage, scan time.
                StringBuilder m = new StringBuilder(160);
                m.Append("{\"_meta\":1,\"disk\":").Append(Json(label));
                m.Append(",\"drive\":").Append(Json(root.Substring(0, 2)));
                m.Append(",\"root\":").Append(Json(root));
                m.Append(",\"stage\":").Append(Json(sd.Name));
                m.Append(",\"scanned\":").Append(Json(DateTime.UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'"))).Append("}");
                WriteManifest(manifest, recs, sd.Name, m.ToString());
                Console.WriteLine("  " + manifest);
            }

            // Only produce an errors file when there ARE errors: its absence is
            // the clean-run signal. A stale file from an earlier run is deleted
            // so it can never masquerade as a current problem. BOM-free UTF-8.
            if (_errors.Count > 0)
            {
                using (StreamWriter w = new StreamWriter(errorPath, false, new UTF8Encoding(false)))
                    foreach (string e in _errors) w.WriteLine(e);
            }
            else if (File.Exists(errorPath))
            {
                File.Delete(errorPath);
            }

            if (_abort)
                Console.WriteLine("Stopped by user (Ctrl+C): all progress saved. Re-run the same command to continue.");
            else
                Console.WriteLine("Done.");
            if (_errors.Count > 0) Console.WriteLine("  WARNING: {0} errors, see {1}", _errors.Count, errorPath);
            return _errors.Count > 0 ? 1 : 0;
        }

        // ================= resolve mode: global dedup across all disks =================
        internal class ManFile
        {
            public string Label; public string Root; public string Drive; public string Stage;
            public string FilePath; public string Scanned;
            public List<Rec> Recs = new List<Rec>();
        }

        internal class RRef { public ManFile M; public Rec R; }

        static int ResolveMain(string dir)
        {
            Console.CancelKeyPress += delegate(object s, ConsoleCancelEventArgs e)
            {
                e.Cancel = true;   // graceful: finish current item, save resume state
                _abort = true;
                Console.WriteLine();
                Console.WriteLine("      Ctrl+C received: stopping after the current item (saving state) ...");
            };

            // ---------- load all manifests ----------
            string[] files = Directory.GetFiles(dir, "manifest-*.jsonl");
            if (files.Length == 0)
            {
                Console.WriteLine("No manifest-*.jsonl files in " + dir);
                return 2;
            }
            List<ManFile> mans = new List<ManFile>();
            foreach (string f in files)
            {
                string mid = Path.GetFileNameWithoutExtension(f);    // manifest-<label>-<stage>
                if (!mid.StartsWith("manifest-")) continue;
                mid = mid.Substring("manifest-".Length);
                int lastDash = mid.LastIndexOf('-');
                if (lastDash < 1) continue;
                ManFile m = new ManFile();
                m.Label = mid.Substring(0, lastDash);
                m.Stage = mid.Substring(lastDash + 1);
                m.FilePath = f;
                string[] lines;
                try { lines = File.ReadAllLines(f); }
                catch (Exception ex) { Console.WriteLine("ERROR: cannot read " + f + " :: " + ex.Message); return 2; }
                foreach (string line in lines)
                {
                    if (line.Length == 0) continue;
                    Dictionary<string, string> o;
                    if (!ParseJsonLine(line, out o))
                    {
                        Console.WriteLine("WARN: unparsable line in " + Path.GetFileName(f) + ", skipped");
                        continue;
                    }
                    if (o.ContainsKey("_meta"))
                    {
                        m.Root = o.ContainsKey("root") ? o["root"] : null;
                        m.Drive = o.ContainsKey("drive") ? o["drive"] : null;
                        m.Scanned = o.ContainsKey("scanned") ? o["scanned"] : null;
                        continue;
                    }
                    Rec r = new Rec();
                    r.StageName = (o.ContainsKey("stage") && o["stage"] != null) ? o["stage"] : m.Stage;
                    r.RelPath = o.ContainsKey("path") ? o["path"] : null;
                    r.Ext = o.ContainsKey("ext") ? o["ext"] : null;
                    r.Size = o.ContainsKey("size") ? long.Parse(o["size"]) : 0L;
                    r.Mtime = o.ContainsKey("mtime") ? o["mtime"] : null;
                    r.Fp = o.ContainsKey("fp") ? o["fp"] : null;
                    r.Sha256 = o.ContainsKey("sha256") ? o["sha256"] : null;
                    r.Md5 = o.ContainsKey("md5") ? o["md5"] : null;
                    r.Phash = o.ContainsKey("phash") ? o["phash"] : null;
                    r.ExifDate = o.ContainsKey("exif_date") ? o["exif_date"] : null;
                    r.Make = o.ContainsKey("make") ? o["make"] : null;
                    r.Model = o.ContainsKey("model") ? o["model"] : null;
                    r.Blocks = o.ContainsKey("blocks") ? o["blocks"] : null;
                    r.Err = o.ContainsKey("err") ? o["err"] : null;
                    if (r.RelPath == null) continue;
                    m.Recs.Add(r);
                }
                mans.Add(m);
            }
            long totalRecs = 0;
            Dictionary<string, bool> labelsSeen = new Dictionary<string, bool>(StringComparer.Ordinal);
            foreach (ManFile m in mans) { totalRecs += m.Recs.Count; labelsSeen[m.Label] = true; }
            Console.WriteLine("Loaded {0} manifests, {1} records, {2} disks.", mans.Count, totalRecs, labelsSeen.Count);

            // ---------- tier 1: global size collisions across ALL disks ----------
            Dictionary<long, List<RRef>> bySize = new Dictionary<long, List<RRef>>();
            foreach (ManFile m in mans)
                foreach (Rec r in m.Recs)
                {
                    List<RRef> g;
                    if (!bySize.TryGetValue(r.Size, out g)) { g = new List<RRef>(); bySize[r.Size] = g; }
                    RRef rr = new RRef(); rr.M = m; rr.R = r; g.Add(rr);
                }
            List<RRef> colliders = new List<RRef>();
            foreach (KeyValuePair<long, List<RRef>> kv in bySize)
                if (kv.Value.Count >= 2) colliders.AddRange(kv.Value);
            long colliderBytes = 0;
            foreach (RRef c in colliders) colliderBytes += c.R.Size;
            Console.WriteLine("Tier 1 - global size-collision candidates: {0} files ({1:0.0} GB) across all disks.",
                colliders.Count, colliderBytes / 1073741824.0);

            // group colliders per label so each disk is touched in one coherent pass
            Dictionary<string, List<RRef>> byLabel = new Dictionary<string, List<RRef>>(StringComparer.Ordinal);
            foreach (RRef c in colliders)
            {
                List<RRef> g;
                if (!byLabel.TryGetValue(c.M.Label, out g)) { g = new List<RRef>(); byLabel[c.M.Label] = g; }
                g.Add(c);
            }

            // ---------- tier 2, stage A: head fingerprints, ONE WORKER PER DISK ----------
            // Each disk is an independent spindle: working all disks concurrently is
            // bounded by the slowest disk, not the sum of all. Records belong to
            // exactly one label, so workers never share data.
            // Stage A reads only 16KB per file (files <= 16KB are fully hashed by the
            // same read); only (size + head) collisions pay for a tail read in stage B.
            _pending = 0;
            List<Thread> workers = new List<Thread>();
            // Read cost is deterministic (we know every size): budget the bytes
            // per disk up front so each worker can print a real ETA.
            Dictionary<string, long> estA = new Dictionary<string, long>(StringComparer.Ordinal);
            long estATotal = 0, countATotal = 0;
            foreach (KeyValuePair<string, List<RRef>> kv in byLabel)
            {
                long est = 0;
                foreach (RRef c in kv.Value)
                    if (c.R.Size > 0) est += Math.Min(c.R.Size, 16 * 1024);
                estA[kv.Key] = est;
                estATotal += est;
                countATotal += kv.Value.Count;
            }
            P(string.Format("Stage A - head fingerprints: {0:N0} files, est {1:0.0} GB of reads, all disks in parallel.",
                countATotal, estATotal / 1073741824.0));
            Stopwatch phaseClock = Stopwatch.StartNew();
            foreach (KeyValuePair<string, List<RRef>> kv in byLabel)
            {
                if (_abort) break;
                string label = kv.Key;
                List<RRef> list = kv.Value;
                long est = estA[label];
                Thread t = new Thread(delegate() { FingerprintStageA(dir, label, list, est); });
                t.Start();
                workers.Add(t);
            }
            foreach (Thread t in workers) t.Join();
            workers.Clear();
            long pending = Interlocked.Read(ref _pending);
            P(string.Format("Stage A complete: {0:0.0} GB read in {1:0.0} min.", _bytesHashed / 1073741824.0,
                phaseClock.Elapsed.TotalMinutes));

            // ---------- global grouping on (size + fingerprint) ----------
            Dictionary<string, List<RRef>> byFp = new Dictionary<string, List<RRef>>(StringComparer.Ordinal);
            foreach (RRef c in colliders)
            {
                if (c.R.Fp == null) continue;
                string key = c.R.Size + "|" + c.R.Fp;
                List<RRef> g;
                if (!byFp.TryGetValue(key, out g)) { g = new List<RRef>(); byFp[key] = g; }
                g.Add(c);
            }

            // ---------- tier 2, stage B: tail fingerprints for head-collisions only ----------
            Dictionary<string, List<RRef>> needTail = new Dictionary<string, List<RRef>>(StringComparer.Ordinal);
            foreach (KeyValuePair<string, List<RRef>> kv in byFp)
                if (kv.Value.Count >= 2)
                    foreach (RRef c in kv.Value)
                        if (c.R.Fp.StartsWith("h16:"))
                        {
                            List<RRef> g;
                            if (!needTail.TryGetValue(c.M.Label, out g)) { g = new List<RRef>(); needTail[c.M.Label] = g; }
                            g.Add(c);
                        }
            long tailCount = 0, tailEstTotal = 0;
            Dictionary<string, long> estB = new Dictionary<string, long>(StringComparer.Ordinal);
            foreach (KeyValuePair<string, List<RRef>> kv in needTail)
            {
                tailCount += kv.Value.Count;
                long est = 0;
                foreach (RRef c in kv.Value) est += Math.Min(c.R.Size, 128 * 1024);
                estB[kv.Key] = est;
                tailEstTotal += est;
            }
            P(string.Format("Stage B - (size + head) collisions needing a tail read: {0:N0} files, est {1:0.0} GB.",
                tailCount, tailEstTotal / 1073741824.0));
            phaseClock.Restart();
            foreach (KeyValuePair<string, List<RRef>> kv in needTail)
            {
                if (_abort) break;
                string label = kv.Key;
                List<RRef> list = kv.Value;
                long est = estB[label];
                Thread t = new Thread(delegate() { FingerprintStageB(dir, label, list, est); });
                t.Start();
                workers.Add(t);
            }
            foreach (Thread t in workers) t.Join();
            workers.Clear();
            P(string.Format("Stage B complete: {0:0.0} GB read in {1:0.0} min.", _bytesHashed / 1073741824.0,
                phaseClock.Elapsed.TotalMinutes));

            // ---------- tier 3: full hash for probable duplicates, one worker per disk ----------
            byFp = new Dictionary<string, List<RRef>>(StringComparer.Ordinal);
            foreach (RRef c in colliders)
            {
                if (c.R.Fp == null) continue;
                string key = c.R.Size + "|" + c.R.Fp;
                List<RRef> g;
                if (!byFp.TryGetValue(key, out g)) { g = new List<RRef>(); byFp[key] = g; }
                g.Add(c);
            }
            Dictionary<string, List<RRef>> needFullMap = new Dictionary<string, List<RRef>>(StringComparer.Ordinal);
            long fullCount = 0, fullBytes = 0;
            foreach (KeyValuePair<string, List<RRef>> kv in byFp)
                if (kv.Value.Count >= 2)
                    foreach (RRef c in kv.Value)
                        if (c.R.Fp.StartsWith("p64:") && c.R.Sha256 == null)
                        {
                            List<RRef> g;
                            if (!needFullMap.TryGetValue(c.M.Label, out g)) { g = new List<RRef>(); needFullMap[c.M.Label] = g; }
                            g.Add(c);
                            fullCount++;
                            fullBytes += c.R.Size;
                        }
            P(string.Format("Stage 3 - probable duplicates to confirm with a full hash: {0:N0} files, {1:0.0} GB.",
                fullCount, fullBytes / 1073741824.0));
            Dictionary<string, long> est3 = new Dictionary<string, long>(StringComparer.Ordinal);
            foreach (KeyValuePair<string, List<RRef>> kv in needFullMap)
            {
                long est = 0;
                foreach (RRef c in kv.Value) est += c.R.Size;
                est3[kv.Key] = est;
            }
            if (_noConfirm)
            {
                P("Stage 3 SKIPPED (--no-confirm): groups stay probable (p64 fingerprints only).");
                P("The puller will require --allow-unconfirmed to pull these groups.");
            }
            else
            {
                phaseClock.Restart();
                foreach (KeyValuePair<string, List<RRef>> kv in needFullMap)
                {
                    if (_abort) break;
                    string label = kv.Key;
                    List<RRef> list = kv.Value;
                    long est = est3[label];
                    Thread t = new Thread(delegate() { FullHashStage(dir, label, list, est); });
                    t.Start();
                    workers.Add(t);
                }
                foreach (Thread t in workers) t.Join();
                P(string.Format("Stage 3 complete: {0:0.0} GB read in {1:0.0} min.", _bytesHashed / 1073741824.0,
                    phaseClock.Elapsed.TotalMinutes));
            }

            // ---------- 1.8: EXIF harvest pass (decision 24) ----------
            // One bounded <=64KB head read per image not yet scanned: buys the capture
            // date, camera identity and metadata census for files tier-1 never opened.
            if (!_abort)
            {
                Dictionary<string, List<RRef>> exifMap = new Dictionary<string, List<RRef>>(StringComparer.Ordinal);
                Dictionary<string, long> exifEst = new Dictionary<string, long>(StringComparer.Ordinal);
                long exifTotal = 0, exifBytes = 0;
                foreach (ManFile m in mans)
                {
                    List<RRef> list = new List<RRef>();
                    long est = 0;
                    foreach (Rec r in m.Recs)
                    {
                        if (!_imgExts.Contains(r.Ext)) continue;
                        if (r.Blocks != null) continue;   // already scanned in stage 3 or an earlier pass
                        list.Add(new RRef { M = m, R = r });
                        est += Math.Max(1L, Math.Min(r.Size, 65536L));
                    }
                    if (list.Count == 0) continue;
                    exifMap[m.Label] = list;
                    exifEst[m.Label] = est;
                    exifTotal += list.Count;
                    exifBytes += est;
                }
                if (exifTotal > 0)
                {
                    P(string.Format("Stage EXIF - first-read metadata harvest: {0:N0} images, est {1:0.0} GB of head reads.",
                        exifTotal, exifBytes / 1073741824.0));
                    phaseClock.Restart();
                    workers.Clear();
                    foreach (KeyValuePair<string, List<RRef>> kv in exifMap)
                    {
                        if (_abort) break;
                        string lbl = kv.Key;
                        List<RRef> exList = kv.Value;
                        long exEst = exifEst[lbl];
                        Thread t = new Thread(delegate() { ExifHarvestStage(dir, lbl, exList, exEst); });
                        t.Start();
                        workers.Add(t);
                    }
                    foreach (Thread t in workers) t.Join();
                    P(string.Format("EXIF harvest complete in {0:0.0} min.", phaseClock.Elapsed.TotalMinutes));
                }
            }

            // ---------- duplicate statistics (name is a REPORT signal, never a criterion) ----------
            long dupGroups = 0, dupFiles = 0, sameNameGroups = 0, unconfirmed = 0;
            foreach (KeyValuePair<string, List<RRef>> kv in byFp)
            {
                if (kv.Value.Count < 2) continue;
                dupGroups++;
                dupFiles += kv.Value.Count - 1;
                string winnerName = NameOf(kv.Value[0].R.RelPath);
                bool allSame = true;
                foreach (RRef c in kv.Value)
                    if (NameOf(c.R.RelPath) != winnerName) { allSame = false; break; }
                if (allSame) sameNameGroups++;
                foreach (RRef c in kv.Value)
                    if (c.R.Sha256 == null) { unconfirmed++; break; }
            }
            if (dupGroups > 0)
                Console.WriteLine("Duplicate groups: {0} groups, {1} duplicate files. {2:0}% of groups share identical names. Unconfirmed: {3} groups.",
                    dupGroups, dupFiles, 100.0 * sameNameGroups / dupGroups, unconfirmed);

            // ---------- rewrite manifests with fp/sha256 filled in ----------
            int rewritten = 0;
            foreach (ManFile m in mans)
            {
                StringBuilder meta = new StringBuilder(220);
                meta.Append("{\"_meta\":1,\"disk\":").Append(Json(m.Label));
                meta.Append(",\"drive\":").Append(Json(m.Drive != null ? m.Drive : ""));
                meta.Append(",\"root\":").Append(Json(m.Root != null ? m.Root : ""));
                meta.Append(",\"stage\":").Append(Json(m.Stage));
                meta.Append(",\"scanned\":").Append(Json(m.Scanned != null ? m.Scanned : ""));
                meta.Append(",\"resolved\":").Append(Json(DateTime.UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'"))).Append("}");
                WriteManifest(m.FilePath, m.Recs, m.Stage, meta.ToString());
                rewritten++;
            }

            string resolveErr = Path.Combine(dir, "resolve-errors.txt");
            if (_errors.Count > 0)
            {
                using (StreamWriter w = new StreamWriter(resolveErr, false, new UTF8Encoding(false)))
                    foreach (string e in _errors) w.WriteLine(e);
            }
            else if (File.Exists(resolveErr))
            {
                File.Delete(resolveErr);   // stale errors from an earlier resolve
            }

            if (pending > 0) Console.WriteLine("PENDING: {0} candidates on detached disks. Attach them and re-run --resolve.", pending);
            if (unconfirmed > 0) Console.WriteLine("WARNING: {0} duplicate group(s) not content-confirmed. The puller will refuse until they are resolved (attach disks, re-run).", unconfirmed);
            if (_abort) Console.WriteLine("Stopped by user: all progress saved in resume files. Re-run --resolve to continue.");
            else Console.WriteLine("Resolve complete. Manifests rewritten: " + rewritten + ".");
            return (pending > 0 || _errors.Count > 0 || unconfirmed > 0) ? 1 : 0;
        }

        // ---------------- resolve workers: one thread per disk ----------------
        // Each disk is an independent spindle; each worker touches only its own
        // label's records, its own resume file, and the lock-protected helpers.
        static long _pending = 0;

        // ==================== 1.8: first-read metadata harvest ====================

        // Resume tail for the extra keys. includeDate=false for EXIF-pass lines,
        // where the date already sits at the head of the value.
        static string ExifTail(Rec r, bool includeDate)
        {
            StringBuilder sb = new StringBuilder();
            if (includeDate && r.ExifDate != null) sb.Append("|ex:").Append(r.ExifDate);
            if (r.Make != null) sb.Append("|mk:").Append(SanitizeKv(r.Make));
            if (r.Model != null) sb.Append("|mo:").Append(SanitizeKv(r.Model));
            if (r.Blocks != null) sb.Append("|bl:").Append(r.Blocks);
            return sb.ToString();
        }

        static string SanitizeKv(string v)
        {
            return v.Replace('|', ' ').Replace('\t', ' ').Replace('\r', ' ').Replace('\n', ' ');
        }

        // Minimal, bounded, hand-rolled EXIF/XMP/IPTC scanner over the head bytes
        // (decision 24; the sanctioned exception to decision 8 - no exiftool-class
        // parser ever runs in the scrape loop). Anything unexpected: no result,
        // never an error, never a hang. JPEG: walk segments; TIFF-based files
        // (scans, camera RAW): parse IFD0 directly.
        static void ExifScan(string path, Rec r)
        {
            try
            {
                byte[] head = new byte[65536];
                int n;
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read,
                    FileShare.Read | FileShare.Write | FileShare.Delete))
                    n = fs.Read(head, 0, head.Length);
                if (n < 8) { r.Blocks = "-"; return; }
                string blocks = "";
                bool hasXmp = false, hasIptc = false;
                int tiff = -1;
                if (head[0] == 0xFF && head[1] == 0xD8)
                {
                    int p = 2;
                    while (p + 4 <= n)
                    {
                        if (head[p] != 0xFF) break;
                        int marker = head[p + 1];
                        if (marker == 0xD8 || marker == 0x01 || (marker >= 0xD0 && marker <= 0xD7)) { p += 2; continue; }
                        if (marker == 0xDA || marker == 0xD9) break;   // image data / EOI: stop
                        int segLen = (head[p + 2] << 8) | head[p + 3];
                        if (segLen < 2 || p + 2 + segLen > n) break;
                        int dataStart = p + 4;
                        int dataLen = segLen - 2;
                        if (marker == 0xE1 && dataLen > 6)
                        {
                            // "Exif\0\0" -> TIFF structure follows
                            if (head[dataStart] == 0x45 && head[dataStart + 1] == 0x78
                                && head[dataStart + 2] == 0x69 && head[dataStart + 3] == 0x66
                                && head[dataStart + 4] == 0x00 && head[dataStart + 5] == 0x00)
                            { tiff = dataStart + 6; blocks += "E"; }
                            // "http://ns.adobe.com/xap/1.0/" -> XMP (decision 24 census)
                            else if (dataLen > 28 && head[dataStart] == 0x68 && head[dataStart + 1] == 0x74
                                && head[dataStart + 2] == 0x74 && head[dataStart + 3] == 0x70
                                && head[dataStart + 4] == 0x3A && head[dataStart + 5] == 0x2F
                                && head[dataStart + 6] == 0x2F && head[dataStart + 7] == 0x6E
                                && head[dataStart + 8] == 0x73 && head[dataStart + 9] == 0x2E
                                && head[dataStart + 10] == 0x61 && head[dataStart + 11] == 0x64
                                && head[dataStart + 12] == 0x6F && head[dataStart + 13] == 0x62
                                && head[dataStart + 14] == 0x65 && head[dataStart + 15] == 0x2E
                                && head[dataStart + 16] == 0x63 && head[dataStart + 17] == 0x6F
                                && head[dataStart + 18] == 0x6D && head[dataStart + 19] == 0x2F
                                && head[dataStart + 20] == 0x78 && head[dataStart + 21] == 0x61
                                && head[dataStart + 22] == 0x70 && head[dataStart + 23] == 0x2F
                                && head[dataStart + 24] == 0x31 && head[dataStart + 25] == 0x2E
                                && head[dataStart + 26] == 0x30 && head[dataStart + 27] == 0x2F)
                                hasXmp = true;
                        }
                        else if (marker == 0xED && dataLen > 14
                            && head[dataStart] == 0x50 && head[dataStart + 1] == 0x68
                            && head[dataStart + 2] == 0x6F && head[dataStart + 3] == 0x74
                            && head[dataStart + 4] == 0x6F && head[dataStart + 5] == 0x73
                            && head[dataStart + 6] == 0x68 && head[dataStart + 7] == 0x6F
                            && head[dataStart + 8] == 0x70 && head[dataStart + 9] == 0x20
                            && head[dataStart + 10] == 0x33 && head[dataStart + 11] == 0x2E
                            && head[dataStart + 12] == 0x30 && head[dataStart + 13] == 0x00)
                            hasIptc = true;   // "Photoshop 3.0\0" -> IPTC-IIM
                        p = dataStart + dataLen;
                    }
                }
                else if ((head[0] == 0x49 && head[1] == 0x49 && head[2] == 42 && head[3] == 0) ||
                         (head[0] == 0x4D && head[1] == 0x4D && head[2] == 0 && head[3] == 42))
                { tiff = 0; blocks += "E"; }   // TIFF-based (scans, camera RAW)
                if (hasXmp) blocks += "X";
                if (hasIptc) blocks += "I";
                string date = null, make = null, model = null;
                if (tiff >= 0) ReadTiffIfd(head, n, tiff, ref date, ref make, ref model);
                r.ExifDate = date;
                r.Make = make;
                r.Model = model;
                r.Blocks = blocks.Length == 0 ? "-" : blocks;
            }
            catch { }   // unreadable now (detached/flaky): leave unscanned, a re-run retries
        }

        static void ReadTiffIfd(byte[] b, int n, int tiffOff, ref string date, ref string make, ref string model)
        {
            try
            {
                if (tiffOff < 0 || tiffOff + 8 > n) return;
                bool le = b[tiffOff] == 0x49;   // "II" little endian, "MM" big
                int ifd0 = ReadU32(b, tiffOff + 4, le);
                if (ifd0 <= 0) return;
                int o = tiffOff + ifd0;
                if (o + 2 > n) return;
                int count = ReadU16(b, o, le);
                if (count > 512) return;   // malformed: bail (bounded)
                o += 2;
                int exifIfd = -1;
                for (int i = 0; i < count && o + 12 <= n; i++, o += 12)
                {
                    int tag = ReadU16(b, o, le);
                    int type = ReadU16(b, o + 2, le);
                    int cnt = ReadU32(b, o + 4, le);
                    if (cnt < 0) continue;
                    int typesz = TypeSize(type);
                    if (typesz == 0) continue;
                    long byteLen = (long)typesz * cnt;
                    int valOff = o + 8;   // value inline when it fits in 4 bytes
                    if (byteLen > 4)
                    {
                        valOff = tiffOff + ReadU32(b, o + 8, le);
                        if (valOff < 0 || valOff >= n || valOff + byteLen > n) continue;
                    }
                    if (valOff < 0 || valOff >= n) continue;
                    if (tag == 0x010F && make == null) make = ReadAscii(b, valOff, cnt);
                    else if (tag == 0x0110 && model == null) model = ReadAscii(b, valOff, cnt);
                    else if (tag == 0x8769) exifIfd = ReadU32(b, o + 8, le);
                }
                if (exifIfd > 0)
                {
                    int e = tiffOff + exifIfd;
                    if (e >= 0 && e + 2 <= n)
                    {
                        int ecnt = ReadU16(b, e, le);
                        if (ecnt > 512) return;
                        int eo = e + 2;
                        for (int i = 0; i < ecnt && eo + 12 <= n; i++, eo += 12)
                        {
                            int tag = ReadU16(b, eo, le);
                            if (tag != 0x9003) continue;   // DateTimeOriginal
                            int type = ReadU16(b, eo + 2, le);
                            int cnt = ReadU32(b, eo + 4, le);
                            if (cnt <= 0 || cnt > 64) continue;
                            int vo = eo + 8;
                            long bl = (long)TypeSize(type) * cnt;
                            if (bl > 4)
                            {
                                vo = tiffOff + ReadU32(b, eo + 8, le);
                                if (vo < 0 || vo >= n || vo + cnt > n) continue;
                            }
                            date = NormalizeExifDate(ReadAscii(b, vo, cnt));
                        }
                    }
                }
            }
            catch { }
        }

        static int ReadU16(byte[] b, int o, bool le)
        {
            return le ? (b[o] | (b[o + 1] << 8)) : ((b[o] << 8) | b[o + 1]);
        }

        static int ReadU32(byte[] b, int o, bool le)
        {
            if (o < 0 || o + 4 > b.Length) return 0;
            return le
                ? (int)((uint)(b[o] | (b[o + 1] << 8) | (b[o + 2] << 16) | (b[o + 3] << 24)))
                : (int)((uint)((b[o] << 24) | (b[o + 1] << 16) | (b[o + 2] << 8) | b[o + 3]));
        }

        static int TypeSize(int t)
        {
            switch (t)
            {
                case 1: case 2: case 6: case 7: return 1;
                case 3: case 8: return 2;
                case 4: case 9: case 11: return 4;
                case 5: case 10: case 12: return 8;
                default: return 0;
            }
        }

        static string ReadAscii(byte[] b, int o, int cnt)
        {
            if (cnt > 128) cnt = 128;
            if (o < 0 || o >= b.Length) return null;
            if (o + cnt > b.Length) cnt = b.Length - o;
            if (cnt <= 0) return null;
            StringBuilder sb = new StringBuilder(cnt);
            for (int i = 0; i < cnt; i++)
            {
                char c = (char)b[o + i];
                if (c == 0) break;
                if (c >= ' ' && c < 127) sb.Append(c);
            }
            string v = sb.ToString().Trim();
            return v.Length == 0 ? null : v;
        }

        // "2011:07:15 10:00:00" -> "2011-07-15T10:00:00"; null when not EXIF-shaped
        static string NormalizeExifDate(string v)
        {
            if (v == null || v.Length < 19) return null;
            if (v[4] != ':' || v[7] != ':') return null;
            if (v[10] != ' ' && v[10] != 'T') return null;
            return v.Substring(0, 4) + "-" + v.Substring(5, 2) + "-" + v.Substring(8, 2)
                + "T" + v.Substring(11).Trim();
        }

        // 1.8: dHash via GDI+ (in-box System.Drawing; build needs /r:System.Drawing.dll).
        // Decode failure of ANY kind -> null. GDI+ is a native decoder: the one place
        // a hostile file could misbehave - accepted for family archives, wrapped so
        // the pipeline never fails because of it.
        static string DhashFile(string path)
        {
            try
            {
                using (Image img = Image.FromFile(path))
                using (Bitmap bmp = new Bitmap(9, 8))
                {
                    using (Graphics g = Graphics.FromImage(bmp))
                        g.DrawImage(img, new Rectangle(0, 0, 9, 8));
                    byte[] lum = new byte[72];
                    for (int y = 0; y < 8; y++)
                        for (int x = 0; x < 9; x++)
                        {
                            Color c = bmp.GetPixel(x, y);
                            lum[y * 9 + x] = (byte)((c.R * 299 + c.G * 587 + c.B * 114) / 1000);
                        }
                    ulong hash = 0;
                    int bit = 63;
                    for (int y = 0; y < 8; y++)
                        for (int x = 0; x < 8; x++)
                        {
                            if (lum[y * 9 + x] > lum[y * 9 + x + 1]) hash |= 1UL << bit;
                            bit--;
                        }
                    return hash.ToString("x16");
                }
            }
            catch { return null; }
        }

        // 1.8: bounded head scan for images tier-1 never opened (decision 24).
        static void ExifHarvestStage(string dir, string label, List<RRef> list, long estBytes)
        {
            try
            {
                string root = list[0].M.Root;
                if (root == null || !DiskAttached(root, list))
                {
                    P(string.Format("Disk {0}: not attached - {1:N0} EXIF candidates pending. Attach it and re-run --resolve.",
                        label, list.Count));
                    Interlocked.Add(ref _pending, list.Count);
                    return;
                }
                Dictionary<string, string> done = LoadResume(Path.Combine(dir, "resume-" + label + ".tsv"));
                StreamWriter rw = new StreamWriter(Path.Combine(dir, "resume-" + label + ".tsv"), true, new UTF8Encoding(false));
                rw.AutoFlush = true;
                P(string.Format("Disk {0}: EXIF harvest - {1:N0} images, est {2:0.0} GB of head reads.",
                    label, list.Count, estBytes / 1073741824.0));
                int scanned = 0, reused = 0;
                long myBytes = 0, windowBytes = 0;
                Stopwatch clock = Stopwatch.StartNew();
                foreach (RRef c in list)
                {
                    if (_abort) break;
                    Rec r = c.R;
                    string prev;
                    if (done.TryGetValue(r.RelPath, out prev) && prev.StartsWith("ex:"))
                    { ApplyResumeValue(r, prev); reused++; continue; }
                    ExifScan(root + "\\" + r.RelPath, r);
                    long cost = Math.Max(1L, Math.Min(r.Size, 65536L));
                    myBytes += cost;
                    windowBytes += cost;
                    scanned++;
                    // "ex:<date>" at the head; tail keys only (no duplicate date)
                    rw.Write(EscapeTsv(r.RelPath)); rw.Write('\t');
                    rw.WriteLine("ex:" + (r.ExifDate == null ? "" : r.ExifDate) + ExifTail(r, false));
                    if (clock.ElapsedMilliseconds >= 30000)
                    {
                        double secs = clock.Elapsed.TotalSeconds;
                        double rate = secs > 0 ? windowBytes / 1048576.0 / secs : 0;
                        double eta = rate > 0 ? Math.Max(0, estBytes - myBytes) / 1048576.0 / rate : 0;
                        P(string.Format("      {0}: EXIF {1:N0}/{2:N0} ({3:0}%), {4:0.0} MB/s, ETA ~{5:00}:{6:00}",
                            label, scanned + reused, list.Count,
                            100.0 * (scanned + reused) / Math.Max(1, list.Count),
                            rate, (int)(eta / 60), ((int)eta) % 60));
                        clock.Restart();
                        windowBytes = 0;
                    }
                }
                rw.Close();
                P(string.Format("Disk {0}: EXIF harvest done - {1} scanned (reused {2}).", label, scanned, reused));
            }
            catch (Exception ex)
            {
                E("THREAD exif " + label + " :: " + ex.Message.Replace('\r', ' ').Replace('\n', ' '));
            }
        }

        static void FingerprintStageA(string dir, string label, List<RRef> list, long estBytes)
        {
            try
            {
                string root = list[0].M.Root;
                if (root == null || !DiskAttached(root, list))
                {
                    P(string.Format("Disk {0}: not attached (or sample check failed) - {1} candidates pending. Attach it and re-run --resolve.",
                        label, list.Count));
                    Interlocked.Add(ref _pending, list.Count);
                    return;
                }
                Dictionary<string, string> done = LoadResume(Path.Combine(dir, "resume-" + label + ".tsv"));
                StreamWriter rw = new StreamWriter(Path.Combine(dir, "resume-" + label + ".tsv"), true, new UTF8Encoding(false));
                rw.AutoFlush = true;   // survive crashes: every result lands on disk immediately
                P(string.Format("Disk {0}: stage A - {1:N0} candidates, est {2:0.0} GB of head reads.",
                    label, list.Count, estBytes / 1073741824.0));
                int reused = 0, fresh = 0, failed = 0;
                long myBytes = 0, windowBytes = 0;
                Stopwatch clock = Stopwatch.StartNew();
                foreach (RRef c in list)
                {
                    if (_abort) break;
                    Rec r = c.R;
                    if (r.Size == 0)
                    {
                        // all empty files are trivially identical, never read them
                        r.Sha256 = EmptySha256;
                        r.Fp = "sha256:" + EmptySha256;
                        continue;
                    }
                    if (r.Fp != null) { reused++; continue; }   // manifest already resolved by an earlier pass
                    string prev;
                    if (done.TryGetValue(r.RelPath, out prev) && prev.Length > 0 && !prev.StartsWith("ex:"))
                    {
                        ApplyResumeValue(r, prev);
                        reused++;
                        continue;
                    }
                    string err;
                    string fp = FingerprintHead(root, r.RelPath, r.Size, out err);
                    long readCost = Math.Min(r.Size, 16 * 1024);   // deterministic read cost
                    myBytes += readCost;
                    windowBytes += readCost;
                    if (fp != null)
                    {
                        r.Fp = fp;
                        if (fp.StartsWith("sha256:")) r.Sha256 = fp.Substring(7);
                        rw.Write(EscapeTsv(r.RelPath)); rw.Write('\t'); rw.WriteLine(fp);
                        fresh++;
                    }
                    else
                    {
                        r.Err = err;
                        failed++;
                        E("HEADFP " + label + " " + r.RelPath + " :: " + err);
                    }
                    if (clock.ElapsedMilliseconds >= 30000)
                    {
                        double secs = clock.Elapsed.TotalSeconds;
                        double rate = secs > 0 ? windowBytes / 1048576.0 / secs : 0;
                        double eta = rate > 0 ? Math.Max(0, estBytes - myBytes) / 1048576.0 / rate : 0;
                        P(string.Format("      {0}: A {1:N0}/{2:N0} ({3:0}%) {4:0.00}/{5:0.0} GB, {6:0.0} MB/s, ETA ~{7:00}:{8:00}",
                            label, reused + fresh, list.Count,
                            100.0 * (reused + fresh) / Math.Max(1, list.Count),
                            myBytes / 1073741824.0, estBytes / 1073741824.0, rate,
                            (int)(eta / 60), ((int)eta) % 60));
                        clock.Restart();
                        windowBytes = 0;
                    }
                }
                rw.Close();
                P(string.Format("Disk {0}: stage A done - {1} head fingerprints (reused {2}), failed {3}.", label, fresh, reused, failed));
            }
            catch (Exception ex)
            {
                E("THREAD stageA " + label + " :: " + ex.Message.Replace('\r', ' ').Replace('\n', ' '));
            }
        }

        static void FingerprintStageB(string dir, string label, List<RRef> list, long estBytes)
        {
            try
            {
                string root = list[0].M.Root;
                Dictionary<string, string> done = LoadResume(Path.Combine(dir, "resume-" + label + ".tsv"));
                StreamWriter rw = new StreamWriter(Path.Combine(dir, "resume-" + label + ".tsv"), true, new UTF8Encoding(false));
                rw.AutoFlush = true;
                int fresh = 0, reused = 0, failed = 0;
                long myBytes = 0, windowBytes = 0;
                Stopwatch clock = Stopwatch.StartNew();
                foreach (RRef c in list)
                {
                    if (_abort) break;
                    Rec r = c.R;
                    string prev;
                    if (done.TryGetValue(r.RelPath, out prev) && prev.StartsWith("p64:"))
                    { r.Fp = prev; reused++; continue; }
                    string err;
                    string fp = FingerprintFile(root, r.RelPath, r.Size, out err);   // 64KB head + 64KB tail
                    long readCost = Math.Min(r.Size, 128 * 1024);
                    myBytes += readCost;
                    windowBytes += readCost;
                    if (fp != null)
                    {
                        r.Fp = fp;
                        rw.Write(EscapeTsv(r.RelPath)); rw.Write('\t'); rw.WriteLine(fp);
                        fresh++;
                    }
                    else
                    {
                        r.Err = err;
                        failed++;
                        E("TAILFP " + label + " " + r.RelPath + " :: " + err);
                    }
                    if (clock.ElapsedMilliseconds >= 30000)
                    {
                        double secs = clock.Elapsed.TotalSeconds;
                        double rate = secs > 0 ? windowBytes / 1048576.0 / secs : 0;
                        double eta = rate > 0 ? Math.Max(0, estBytes - myBytes) / 1048576.0 / rate : 0;
                        P(string.Format("      {0}: B {1:N0}/{2:N0} ({3:0}%) {4:0.00}/{5:0.0} GB, {6:0.0} MB/s, ETA ~{7:00}:{8:00}",
                            label, reused + fresh, list.Count,
                            100.0 * (reused + fresh) / Math.Max(1, list.Count),
                            myBytes / 1073741824.0, estBytes / 1073741824.0, rate,
                            (int)(eta / 60), ((int)eta) % 60));
                        clock.Restart();
                        windowBytes = 0;
                    }
                }
                rw.Close();
                P(string.Format("Disk {0}: stage B done - {1} tail fingerprints (reused {2}), failed {3}.", label, fresh, reused, failed));
            }
            catch (Exception ex)
            {
                E("THREAD stageB " + label + " :: " + ex.Message.Replace('\r', ' ').Replace('\n', ' '));
            }
        }

        static void FullHashStage(string dir, string label, List<RRef> list, long estBytes)
        {
            try
            {
                string root = list[0].M.Root;
                Dictionary<string, string> done = LoadResume(Path.Combine(dir, "resume-" + label + ".tsv"));
                StreamWriter rw = new StreamWriter(Path.Combine(dir, "resume-" + label + ".tsv"), true, new UTF8Encoding(false));
                rw.AutoFlush = true;
                long doneCount = 0, reuseCount = 0, failCount = 0;
                long myBytes = 0, windowBytes = 0;
                Stopwatch clock = Stopwatch.StartNew();
                foreach (RRef c in list)
                {
                    if (_abort) break;
                    Rec r = c.R;
                    string prev;
                    if (done.TryGetValue(r.RelPath, out prev) && prev.StartsWith("sha256:"))
                    { ApplyResumeValue(r, prev); reuseCount++; continue; }
                    string err;
                    string md5;
                    string sha = HashFile(root, r.RelPath, out md5, out err);
                    myBytes += r.Size;
                    windowBytes += r.Size;
                    if (sha != null)
                    {
                        r.Sha256 = sha;
                        r.Md5 = md5;
                        doneCount++;
                        // 1.8 gold harvest: dHash + EXIF census ride the same (cache-warm) file
                        if (_imgExts.Contains(r.Ext))
                        {
                            string ph = DhashFile(root + "\\" + r.RelPath);
                            if (ph != null) r.Phash = ph;
                        }
                        ExifScan(root + "\\" + r.RelPath, r);
                        // 1.7/1.8: all keys in one resume line; ApplyResumeValue parses this back
                        rw.Write(EscapeTsv(r.RelPath)); rw.Write('\t');
                        rw.WriteLine("sha256:" + sha + "|md5:" + md5
                            + (r.Phash != null ? "|ph:" + r.Phash : "") + ExifTail(r, true));
                    }
                    else
                    {
                        r.Err = err;
                        failCount++;
                        E("FULLHASH " + label + " " + r.RelPath + " :: " + err);
                    }
                    if (clock.ElapsedMilliseconds >= 30000)
                    {
                        double secs = clock.Elapsed.TotalSeconds;
                        double rate = secs > 0 ? windowBytes / 1048576.0 / secs : 0;
                        double eta = rate > 0 ? Math.Max(0, estBytes - myBytes) / 1048576.0 / rate : 0;
                        P(string.Format("      {0}: T3 {1:N0}/{2:N0} ({3:0}%) {4:0.00}/{5:0.0} GB, {6:0.0} MB/s, ETA ~{7:00}:{8:00}",
                            label, doneCount + reuseCount, list.Count,
                            100.0 * (doneCount + reuseCount) / Math.Max(1, list.Count),
                            myBytes / 1073741824.0, estBytes / 1073741824.0, rate,
                            (int)(eta / 60), ((int)eta) % 60));
                        clock.Restart();
                        windowBytes = 0;
                    }
                }
                rw.Close();
                P(string.Format("Disk {0}: stage 3 done - {1} confirmed (reused {2}), failed {3}.", label, doneCount, reuseCount, failCount));
            }
            catch (Exception ex)
            {
                E("THREAD tier3 " + label + " :: " + ex.Message.Replace('\r', ' ').Replace('\n', ' '));
            }
        }

        // Stage-A fingerprint: ONE seek per file. Files <= 16KB are fully hashed by
        // the same read; larger files get a 16KB head hash. Only (size + head)
        // collisions pay for the tail read (stage B) - same-camera JPEGs that
        // share templated EXIF heads just trigger a tail read that separates them.
        static string FingerprintHead(string root, string relPath, long size, out string err)
        {
            err = null;
            string plain = root + "\\" + relPath;
            string firstErr;
            string fp = TryFingerprintHead(plain, size, out firstErr);
            if (fp == null) fp = TryFingerprintHead("\\\\?\\" + plain, size, out firstErr);   // long-path fallback
            if (fp == null) err = firstErr;
            return fp;
        }

        static string TryFingerprintHead(string path, long size, out string err)
        {
            err = null;
            const int head = 16 * 1024;
            try
            {
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read,
                    FileShare.Read | FileShare.Write | FileShare.Delete))
                using (SHA256 sha = SHA256.Create())
                {
                    if (fs.Length != size) { err = "size changed since enumeration"; return null; }
                    byte[] buf = new byte[head];
                    if (size <= head)
                    {
                        long total = 0; int n;
                        while ((n = fs.Read(buf, 0, buf.Length)) > 0)
                        {
                            Interlocked.Add(ref _bytesHashed, n);
                            sha.TransformBlock(buf, 0, n, null, 0);
                            total += n;
                        }
                        if (total != size) { err = "read incomplete"; return null; }
                        sha.TransformFinalBlock(buf, 0, 0);
                        return "sha256:" + Hex(sha.Hash);
                    }
                    int got = fs.Read(buf, 0, head);
                    Interlocked.Add(ref _bytesHashed, got);
                    sha.TransformBlock(buf, 0, got, null, 0);
                    sha.TransformFinalBlock(buf, 0, 0);
                    return "h16:" + Hex(sha.Hash);
                }
            }
            catch (Exception ex)
            {
                err = ex.Message.Replace('\r', ' ').Replace('\n', ' ');
                return null;
            }
        }

        // Stage-B fingerprint: 128KB head+tail partial, for (size + head) colliders only.
        // The tail (end of compressed data) breaks same-camera EXIF template matches.
        static string FingerprintFile(string root, string relPath, long size, out string err)
        {
            err = null;
            string plain = root + "\\" + relPath;
            string firstErr;
            string fp = TryFingerprint(plain, size, out firstErr);
            if (fp == null) fp = TryFingerprint("\\\\?\\" + plain, size, out firstErr);   // long-path fallback
            if (fp == null) err = firstErr;
            return fp;
        }

        static string TryFingerprint(string path, long size, out string err)
        {
            err = null;
            const int part = 64 * 1024;
            try
            {
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read,
                    FileShare.Read | FileShare.Write | FileShare.Delete))
                using (SHA256 sha = SHA256.Create())
                {
                    if (fs.Length != size) { err = "size changed since enumeration"; return null; }
                    byte[] buf = new byte[part];
                    if (size <= 2 * part)
                    {
                        long total = 0; int n;
                        while ((n = fs.Read(buf, 0, buf.Length)) > 0)
                        {
                            Interlocked.Add(ref _bytesHashed, n);
                            sha.TransformBlock(buf, 0, n, null, 0);
                            total += n;
                        }
                        if (total != size) { err = "read incomplete"; return null; }
                        sha.TransformFinalBlock(buf, 0, 0);
                        return "sha256:" + Hex(sha.Hash);
                    }
                    int head = fs.Read(buf, 0, part);
                    Interlocked.Add(ref _bytesHashed, head);
                    sha.TransformBlock(buf, 0, head, null, 0);
                    fs.Seek(-part, SeekOrigin.End);
                    int tail = fs.Read(buf, 0, part);
                    Interlocked.Add(ref _bytesHashed, tail);
                    sha.TransformBlock(buf, 0, tail, null, 0);
                    sha.TransformFinalBlock(buf, 0, 0);
                    return "p64:" + Hex(sha.Hash);
                }
            }
            catch (Exception ex)
            {
                err = ex.Message.Replace('\r', ' ').Replace('\n', ' ');
                return null;
            }
        }

        // Guard against reused drive letters: a majority of sample records
        // (path exists + exact size) must match before the disk is trusted.
        static bool DiskAttached(string root, List<RRef> refs)
        {
            int tested = 0, matched = 0;
            int step = Math.Max(1, refs.Count / 5);
            for (int i = 0; i < refs.Count && tested < 5; i += step)
            {
                Rec r = refs[i].R;
                if (r.RelPath == null) continue;
                tested++;
                try
                {
                    FileInfo fi = new FileInfo(root + "\\" + r.RelPath);
                    if (fi.Exists && fi.Length == r.Size) matched++;
                }
                catch { }
            }
            return tested > 0 && matched * 2 > tested;
        }

        static void ApplyResumeValue(Rec r, string v)
        {
            // 1.7/1.8 resume grammar. Full-hash lines carry extra keys after '|':
            //   "sha256:<hex>|md5:<hex>|ph:<hex>|ex:<date>|mk:<make>|mo:<model>|bl:<E,X,I>"
            // EXIF-pass lines have no fp key at all:
            //   "ex:<date>|mk:...|mo:...|bl:..."
            // fp/sha fields only ever come from the FIRST segment.
            string b = v;
            int bar = v.IndexOf('|');
            if (bar >= 0)
            {
                b = v.Substring(0, bar);
                string[] parts = v.Split('|');
                for (int i = 1; i < parts.Length; i++)
                {
                    int c = parts[i].IndexOf(':');
                    if (c <= 0) continue;
                    string key = parts[i].Substring(0, c);
                    string val = parts[i].Substring(c + 1);
                    if (key == "md5") r.Md5 = val;
                    else if (key == "ph") r.Phash = val;
                    else if (key == "ex") r.ExifDate = val.Length == 0 ? null : val;
                    else if (key == "mk") r.Make = val.Length == 0 ? null : val;
                    else if (key == "mo") r.Model = val.Length == 0 ? null : val;
                    else if (key == "bl") r.Blocks = val.Length == 0 ? null : val;
                }
            }
            if (b.StartsWith("sha256:")) { r.Fp = b; r.Sha256 = b.Substring(7); }
            else if (b.StartsWith("p64:")) { r.Fp = b; }
            else if (b.StartsWith("h16:")) { r.Fp = b; }
            else if (b.StartsWith("ex:"))   // EXIF-pass line: fp/sha stay untouched
            {
                if (r.ExifDate == null && b.Length > 3) r.ExifDate = b.Substring(3);
            }
            else { r.Sha256 = b; r.Fp = "sha256:" + b; }   // legacy entries from pre-fingerprint runs
        }

        static Dictionary<string, string> LoadResume(string path)
        {
            Dictionary<string, string> d = new Dictionary<string, string>(StringComparer.Ordinal);
            if (!File.Exists(path)) return d;
            foreach (string line in File.ReadAllLines(path))
            {
                int tab = line.IndexOf('\t');
                if (tab <= 0) continue;
                d[line.Substring(0, tab).Replace("\\t", "\t")] = line.Substring(tab + 1);
            }
            return d;
        }

        static string NameOf(string relPath)
        {
            if (relPath == null) return "";
            int bs = relPath.LastIndexOf('\\');
            return bs < 0 ? relPath : relPath.Substring(bs + 1);
        }

        static string Hex(byte[] hh)
        {
            StringBuilder sb = new StringBuilder(hh.Length * 2);
            foreach (byte b in hh) sb.Append(b.ToString("x2"));
            return sb.ToString();
        }

        // Minimal JSON reader for OUR OWN manifest lines: flat object, string
        // values, integers, null, booleans. Not a general-purpose JSON parser.
        static bool ParseJsonLine(string s, out Dictionary<string, string> o)
        {
            o = null;
            if (s == null || s.Length < 2 || s[0] != '{') return false;
            Dictionary<string, string> d = new Dictionary<string, string>(StringComparer.Ordinal);
            int i = 1;
            while (true)
            {
                while (i < s.Length && s[i] == ' ') i++;
                if (i >= s.Length) return false;
                if (s[i] == '}') { i++; break; }
                if (s[i] != '"') return false;
                string key;
                if (!ReadString(s, ref i, out key)) return false;
                while (i < s.Length && s[i] == ' ') i++;
                if (i >= s.Length || s[i] != ':') return false;
                i++;
                while (i < s.Length && s[i] == ' ') i++;
                if (i >= s.Length) return false;
                char c = s[i];
                string val;
                if (c == '"') { if (!ReadString(s, ref i, out val)) return false; }
                else if (c == 'n') { if (i + 4 > s.Length || s.Substring(i, 4) != "null") return false; i += 4; val = null; }
                else if (c == 't') { if (i + 4 > s.Length || s.Substring(i, 4) != "true") return false; i += 4; val = "true"; }
                else if (c == 'f') { if (i + 5 > s.Length || s.Substring(i, 5) != "false") return false; i += 5; val = "false"; }
                else
                {
                    int start = i;
                    while (i < s.Length && s[i] != ',' && s[i] != '}' && s[i] != ' ') i++;
                    if (i == start) return false;
                    val = s.Substring(start, i - start);
                }
                d[key] = val;
                while (i < s.Length && s[i] == ' ') i++;
                if (i >= s.Length) return false;
                if (s[i] == ',') { i++; continue; }
                if (s[i] == '}') { i++; break; }
                return false;
            }
            o = d;
            return true;
        }

        static bool ReadString(string s, ref int i, out string val)
        {
            val = null;
            i++;   // skip opening quote
            StringBuilder b = new StringBuilder();
            while (i < s.Length)
            {
                char c = s[i];
                if (c == '"') { i++; val = b.ToString(); return true; }
                if (c == '\\')
                {
                    i++;
                    if (i >= s.Length) return false;
                    char e = s[i];
                    switch (e)
                    {
                        case '"': b.Append('"'); break;
                        case '\\': b.Append('\\'); break;
                        case '/': b.Append('/'); break;
                        case 'n': b.Append('\n'); break;
                        case 'r': b.Append('\r'); break;
                        case 't': b.Append('\t'); break;
                        case 'b': b.Append('\b'); break;
                        case 'f': b.Append('\f'); break;
                        case 'u':
                            if (i + 4 >= s.Length) return false;
                            b.Append((char)Convert.ToInt32(s.Substring(i + 1, 4), 16));
                            i += 4;
                            break;
                        default: return false;
                    }
                    i++;
                }
                else { b.Append(c); i++; }
            }
            return false;
        }

        // ---------- config ----------
        static string FindCfg()
        {
            string cand = Path.Combine(Environment.CurrentDirectory, "mediatypes.cfg");
            if (File.Exists(cand)) return cand;
            cand = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "mediatypes.cfg");
            if (File.Exists(cand)) return cand;
            return null;
        }

        static string CutComment(string s)
        {
            int h = s.IndexOf('#');
            int sc = s.IndexOf(';');
            if (h >= 0 && (sc < 0 || h < sc)) s = s.Substring(0, h);
            else if (sc >= 0) s = s.Substring(0, sc);
            return s.Trim();
        }

        static List<StageDef> DefaultStages()
        {
            List<StageDef> l = new List<StageDef>();
            StageDef p = new StageDef();
            p.Name = "photos"; p.Tool = "exif";
            p.Exts = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (string e in ("jpg jpeg jpe heic heif cr2 crw nef nrw arw dng orf rw2 raf sr2 srf " +
                "pef 3fr x3f mrw erf dcr kdc r3d fff iiq tif tiff").Split(' '))
                p.Exts.Add(e);
            l.Add(p);
            StageDef c = new StageDef();
            c.Name = "clips"; c.Tool = "video";
            c.Exts = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (string e in ("mov avi mp4 m4v mpg mpeg mts m2ts 3gp wmv dv mod tod").Split(' '))
                c.Exts.Add(e);
            l.Add(c);
            return l;
        }

        static List<StageDef> LoadConfig(string path)
        {
            if (path == null || !File.Exists(path))
            {
                Console.WriteLine("Using built-in default stages: [photos] exif, [clips] video.");
                return DefaultStages();
            }
            Console.WriteLine("Using stage config: " + path);
            List<StageDef> stages = new List<StageDef>();
            StageDef cur = null;
            foreach (string raw in File.ReadAllLines(path))
            {
                string line = CutComment(raw.Trim());
                if (line.Length == 0) continue;
                if (line[0] == '[' && line[line.Length - 1] == ']')
                {
                    cur = new StageDef();
                    cur.Name = line.Substring(1, line.Length - 2).Trim();
                    cur.Tool = "none";
                    cur.Exts = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    stages.Add(cur);
                    continue;
                }
                int eq = line.IndexOf('=');
                if (eq <= 0 || cur == null) continue;
                string key = line.Substring(0, eq).Trim().ToLowerInvariant();
                string val = line.Substring(eq + 1).Trim();
                if (key == "tool") cur.Tool = val.ToLowerInvariant();
                else if (key == "extensions")
                {
                    foreach (string e in val.Split(new char[] { ' ', '\t' }, StringSplitOptions.RemoveEmptyEntries))
                        cur.Exts.Add(e.ToLowerInvariant());
                }
            }
            // Drop stages with no extensions (e.g. entirely commented out).
            List<StageDef> ok = new List<StageDef>();
            foreach (StageDef sd in stages) if (sd.Exts.Count > 0) ok.Add(sd);
            return ok;
        }

        // ---------- walking / hashing / output ----------
        static void Walk(string longDir, string relDir, List<Rec> recs)
        {
            if (_abort) return;   // Ctrl+C: unwind the directory recursion quickly
            string pattern = longDir.EndsWith("\\") ? longDir + "*" : longDir + "\\*";
            WIN32_FIND_DATA d;
            IntPtr h = FindFirstFileEx(pattern, FindExInfoBasic, out d, FindExSearchNameMatch,
                IntPtr.Zero, FIND_FIRST_EX_LARGE_FETCH);
            if (h == INVALID_HANDLE_VALUE)
            {
                _errors.Add("DIR " + (relDir.Length == 0 ? "<root>" : relDir) + " :: Win32 error " + Marshal.GetLastWin32Error());
                return;
            }
            try
            {
                do
                {
                    string name = d.cFileName;
                    if (name == "." || name == "..") continue;

                    if ((d.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0)
                    {
                        // Never descend into junctions/symlinks: avoids loops and OneDrive placeholders.
                        if ((d.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) continue;
                        if (SkipDirs.Contains(name)) continue;
                        string relChild = relDir.Length == 0 ? name : relDir + "\\" + name;
                        Walk((longDir.TrimEnd('\\')) + "\\" + name, relChild, recs);
                        continue;
                    }

                    if (IsThumbStore(name))
                    {
                        // 1.8: harvestable thumbnail store / photo-app metadata (decision 25);
                        // never a media record - it goes to thumbs-<label>.txt for the pull
                        if (_harvestList != null)
                            _harvestList.Add(relDir.Length == 0 ? name : relDir + "\\" + name);
                        continue;
                    }
                    int dot = name.LastIndexOf('.');
                    if (dot < 1) continue;
                    string ext = name.Substring(dot + 1);
                    string stageName;
                    if (!_extToStage.TryGetValue(ext, out stageName)) continue;   // not configured: ignored
                    ext = ext.ToLowerInvariant();

                    Rec r = new Rec();
                    r.RelPath = relDir.Length == 0 ? name : relDir + "\\" + name;
                    r.Ext = ext;
                    r.StageName = stageName;
                    r.Size = unchecked((long)(((ulong)d.nFileSizeHigh << 32) | d.nFileSizeLow));
                    long ftLastWrite = unchecked((long)(((ulong)d.ftLastWriteTimeHigh << 32) | d.ftLastWriteTimeLow));
                    r.Mtime = DateTime.FromFileTimeUtc(ftLastWrite).ToString("yyyy-MM-dd'T'HH:mm:ss'Z'");
                    recs.Add(r);
                }
                while (FindNextFile(h, out d));

                int err = Marshal.GetLastWin32Error();
                if (err != ERROR_NO_MORE_FILES)
                    _errors.Add("ENUM " + (relDir.Length == 0 ? "<root>" : relDir) + " :: Win32 error " + err);
            }
            finally { FindClose(h); }
        }

        static string HashFile(string root, string relPath, out string md5, out string err)
        {
            // 1.7: computes BOTH SHA-256 and MD5 in the same pass. Stage 3 is
            // disk-I/O-bound; the second hash costs no extra read and gives
            // every fully-hashed file a permanent cloud-comparable key
            // (Jotta serves MD5, not SHA).
            md5 = null;
            // Open the plain path first: .NET Framework FileStream often rejects
            // "\\?\" device paths outright, and plain paths work for everything
            // under 260 chars (the common case). Only if that fails (genuinely
            // long path) do we retry with the "\\?\" form. Found by test T2.
            string plain = root + "\\" + relPath;
            string firstErr; string m;
            string sha = TryHash(plain, out m, out firstErr);
            if (sha != null) { md5 = m; err = null; return sha; }
            string secondErr;
            sha = TryHash("\\\\?\\" + plain, out m, out secondErr);
            if (sha != null) { md5 = m; err = null; return sha; }
            err = secondErr != null ? secondErr : firstErr;
            return null;
        }

        static string TryHash(string path, out string md5, out string err)
        {
            err = null; md5 = null;
            try
            {
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read,
                    FileShare.Read | FileShare.Write | FileShare.Delete))
                using (SHA256 sha = SHA256.Create())
                using (MD5 md = MD5.Create())
                {
                    byte[] buf = new byte[4 * 1024 * 1024];
                    int n;
                    while ((n = fs.Read(buf, 0, buf.Length)) > 0)
                    {
                        Interlocked.Add(ref _bytesHashed, n);
                        sha.TransformBlock(buf, 0, n, null, 0);
                        md.TransformBlock(buf, 0, n, null, 0);
                    }
                    sha.TransformFinalBlock(buf, 0, 0);
                    md.TransformFinalBlock(buf, 0, 0);
                    md5 = Hex(md.Hash);
                    return Hex(sha.Hash);
                }
            }
            catch (Exception ex)
            {
                err = ex.Message.Replace('\r', ' ').Replace('\n', ' ');
                return null;
            }
        }

        static void WriteManifest(string path, List<Rec> recs, string stageName, string metaLine)
        {
            using (StreamWriter w = new StreamWriter(path, false, new UTF8Encoding(false)))
            {
                w.WriteLine(metaLine);   // header; consumers skip lines containing "_meta"
                foreach (Rec r in recs)
                {
                    if (r.StageName != stageName) continue;
                    StringBuilder sb = new StringBuilder(256);
                    sb.Append("{\"stage\":").Append(Json(r.StageName)).Append(",");
                    sb.Append("\"path\":").Append(Json(r.RelPath)).Append(",");
                    sb.Append("\"ext\":").Append(Json(r.Ext)).Append(",");
                    sb.Append("\"size\":").Append(r.Size).Append(",");
                    sb.Append("\"mtime\":").Append(Json(r.Mtime)).Append(",");
                    if (r.Fp != null) sb.Append("\"fp\":").Append(Json(r.Fp)).Append(",");
                    else sb.Append("\"fp\":null,");
                    if (r.Sha256 != null) sb.Append("\"sha256\":").Append(Json(r.Sha256)).Append(",");
                    else sb.Append("\"sha256\":null,");
                    if (r.Md5 != null) sb.Append("\"md5\":").Append(Json(r.Md5)).Append(",");
                    else sb.Append("\"md5\":null,");
                    if (r.Phash != null) sb.Append("\"phash\":").Append(Json(r.Phash)).Append(",");
                    else sb.Append("\"phash\":null,");
                    if (r.ExifDate != null) sb.Append("\"exif_date\":").Append(Json(r.ExifDate)).Append(",");
                    else sb.Append("\"exif_date\":null,");
                    if (r.Make != null) sb.Append("\"make\":").Append(Json(r.Make)).Append(",");
                    else sb.Append("\"make\":null,");
                    if (r.Model != null) sb.Append("\"model\":").Append(Json(r.Model)).Append(",");
                    else sb.Append("\"model\":null,");
                    if (r.Blocks != null) sb.Append("\"blocks\":").Append(Json(r.Blocks)).Append(",");
                    else sb.Append("\"blocks\":null,");
                    if (r.Err != null) sb.Append("\"err\":").Append(Json(r.Err));
                    else sb.Append("\"err\":null");
                    sb.Append("}");
                    w.WriteLine(sb.ToString());
                }
            }
        }

        static string Json(string s)
        {
            StringBuilder b = new StringBuilder(s.Length + 8);
            b.Append('"');
            foreach (char c in s)
            {
                switch (c)
                {
                    case '"': b.Append("\\\""); break;
                    case '\\': b.Append("\\\\"); break;
                    case '\n': b.Append("\\n"); break;
                    case '\r': b.Append("\\r"); break;
                    case '\t': b.Append("\\t"); break;
                    default:
                        if (c < ' ') b.Append("\\u").Append(((int)c).ToString("x4"));
                        else b.Append(c);
                        break;
                }
            }
            b.Append('"');
            return b.ToString();
        }

        static string EscapeTsv(string s)
        {
            return s.Replace("\t", "\\t").Replace("\n", "\\n").Replace("\r", "\\r");
        }
    }
}
