// diskindexer.cs — Windows-side media disk indexer (config-driven stages).
//
// Phase 1: enumerate files on a disk that match any stage in mediatypes.cfg
//          (metadata only, fast).
// Phase 2: hash ONLY files whose size is shared with another file (dedup candidates).
// Output: one JSONL manifest per stage + resume file, written to an output dir.
//
// Stage definitions come from mediatypes.cfg — the same file the Linux puller
// uses. Without it, built-in defaults apply: [photos] (jpg/heic/raw/tiff, exif)
// and [clips] (camera video formats, video). Screenshots/exports (png, gif,
// webp, bmp, psd) and downloaded video (mkv, webm, flv, vob) are not indexed.
//
// Design rules:
//  - Never crashes on a single bad file; errors are recorded per file and the scan continues.
//  - Crash-resumable: hashing progress is appended to a resume file; re-running skips done work.
//  - Paths stored relative to the disk root (backslash-separated), UTF-8, long-path safe.
//  - Zero install: compiles with the C# compiler that ships with Windows (.NET Framework).
//
// Build:  C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /out:diskindexer.exe diskindexer.cs
// Run:    diskindexer.exe D:\ C:\Manifests
//         (config: mediatypes.cfg in the current directory or beside the exe;
//          optional args: [label] [cfgPath], e.g. diskindexer.exe D:\ C:\M mydisk D:\mediatypes.cfg)

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;

namespace DiskIndexer
{
    internal class Rec
    {
        public string RelPath;
        public string Ext;
        public string StageName;
        public long Size;
        public string Mtime;   // ISO-8601 UTC
        public string Sha256;  // null if not a dedup candidate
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
        static readonly List<string> _errors = new List<string>();
        static long _bytesHashed = 0;
        static volatile bool _abort = false;

        // Skipped anywhere in the tree (system junk / app data, not user media).
        static readonly HashSet<string> SkipDirs = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            "$RECYCLE.BIN", "System Volume Information", "Windows", "Program Files",
            "Program Files (x86)", "ProgramData", "AppData", "Windows.old", "$WinREAgent"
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

        static int Main(string[] args)
        {
            if (args.Length < 2)
            {
                Console.WriteLine("usage: diskindexer.exe <rootPath> <outDir> [label] [cfgPath]");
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

            string resumePath = Path.Combine(outDir, "resume-" + label + ".tsv");
            string errorPath = Path.Combine(outDir, "errors-" + label + ".txt");

            // ---------- Phase 1: enumerate (metadata only) ----------
            Console.WriteLine("[1/2] Enumerating " + root + " ...");
            List<Rec> recs = new List<Rec>();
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

            // ---------- Phase 2: hash size-collision candidates only ----------
            Console.WriteLine("[2/2] Hashing dedup candidates (files sharing their size) ...");
            Dictionary<long, List<Rec>> bySize = new Dictionary<long, List<Rec>>();
            foreach (Rec r in recs)
            {
                List<Rec> g;
                if (!bySize.TryGetValue(r.Size, out g)) { g = new List<Rec>(); bySize[r.Size] = g; }
                g.Add(r);
            }

            // Resume state: relPath -> sha256.
            Dictionary<string, string> done = new Dictionary<string, string>();
            if (File.Exists(resumePath))
            {
                foreach (string line in File.ReadAllLines(resumePath))
                {
                    int tab = line.IndexOf('\t');
                    if (tab <= 0) continue;
                    string p = line.Substring(0, tab).Replace("\\t", "\t");
                    done[p] = line.Substring(tab + 1);
                }
                Console.WriteLine("      Resuming: {0} previously hashed files will be skipped.", done.Count);
            }

            StreamWriter resume = new StreamWriter(resumePath, true, Encoding.UTF8);
            resume.AutoFlush = true;   // every completed hash lands on disk immediately: survive crashes AND show progress
            int hashed = 0, resumed = 0, failures = 0;
            long processed = 0;

            // Pre-count candidates so progress is visible from the start.
            long candidates = 0, candidateBytes = 0, totalBytes = 0;
            foreach (KeyValuePair<long, List<Rec>> kv in bySize)
            {
                if (kv.Value.Count < 2) continue;
                candidates += kv.Value.Count;
                foreach (Rec r in kv.Value) candidateBytes += r.Size;
            }
            foreach (Rec r in recs) totalBytes += r.Size;
            Console.WriteLine("      Dedup candidates: {0} of {1} files ({2:0.0} of {3:0.0} GB media) need hashing.",
                candidates, recs.Count, candidateBytes / 1073741824.0, totalBytes / 1073741824.0);

            Stopwatch reportClock = Stopwatch.StartNew();
            Stopwatch totalClock = Stopwatch.StartNew();
            foreach (KeyValuePair<long, List<Rec>> kv in bySize)
            {
                if (_abort) break;                                   // Ctrl+C: stop hashing, save state below
                if (kv.Value.Count < 2) continue;            // unique size => cannot be a duplicate
                foreach (Rec r in kv.Value)
                {
                    if (_abort) break;
                    if (r.Size == 0) { r.Sha256 = EmptySha256; continue; }  // all empty files identical
                    string prev;
                    if (done.TryGetValue(r.RelPath, out prev) && prev.Length > 0)
                    { r.Sha256 = prev; resumed++; continue; }
                    string err;
                    string sha = HashFile(root, r.RelPath, out err);
                    if (sha != null)
                    {
                        r.Sha256 = sha;
                        resume.Write(EscapeTsv(r.RelPath)); resume.Write('\t'); resume.WriteLine(sha);
                        hashed++;
                    }
                    else
                    {
                        r.Err = err;
                        failures++;
                        _errors.Add("HASH " + r.RelPath + " :: " + err);
                    }
                    processed = hashed + failures;
                    if (reportClock.ElapsedMilliseconds >= 15000)
                    {
                        double secs = totalClock.Elapsed.TotalSeconds;
                        double rate = secs > 0 ? _bytesHashed / 1048576.0 / secs : 0;   // MB/s, new reads only
                        long remaining = candidateBytes - _bytesHashed;                 // ETA assumes no reused hashes
                        double eta = rate > 0 ? remaining / 1048576.0 / rate : 0;
                        int etaMin = (int)(eta / 60); int etaSec = ((int)eta) % 60;
                        Console.WriteLine("      {0}/{1} candidates ({2:0}%), {3:0.0}/{4:0.0} GB read, {5:0.0} MB/s, ETA ~{6:00}:{7:00}, {8} failed",
                            processed, candidates, 100.0 * processed / (candidates > 0 ? candidates : 1),
                            _bytesHashed / 1073741824.0, candidateBytes / 1073741824.0,
                            rate, etaMin, etaSec, failures);
                        reportClock.Restart();
                    }
                }
            }
            resume.Close();
            Console.WriteLine("      Candidates: {0} ({1:0.0} GB). Newly hashed: {2}. Reused: {3}. Failed: {4}.",
                candidates, candidateBytes / 1073741824.0, hashed, resumed, failures);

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

            // BOM-free UTF-8 (project convention): an empty error file must be
            // truly 0 bytes, not a 3-byte UTF-8 BOM. Found by test T2.
            using (StreamWriter w = new StreamWriter(errorPath, false, new UTF8Encoding(false)))
            {
                foreach (string e in _errors) w.WriteLine(e);
            }

            if (_abort)
                Console.WriteLine("Stopped by user (Ctrl+C): all progress saved. Re-run the same command to continue.");
            else
                Console.WriteLine("Done.");
            if (_errors.Count > 0) Console.WriteLine("  WARNING: {0} errors, see {1}", _errors.Count, errorPath);
            return _errors.Count > 0 ? 1 : 0;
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

        static string HashFile(string root, string relPath, out string err)
        {
            // Open the plain path first: .NET Framework FileStream often rejects
            // "\\?\" device paths outright, and plain paths work for everything
            // under 260 chars (the common case). Only if that fails (genuinely
            // long path) do we retry with the "\\?\" form. Found by test T2.
            string plain = root + "\\" + relPath;
            string firstErr;
            string sha = TryHash(plain, out firstErr);
            if (sha != null) { err = null; return sha; }
            string secondErr;
            sha = TryHash("\\\\?\\" + plain, out secondErr);
            if (sha != null) { err = null; return sha; }
            err = secondErr != null ? secondErr : firstErr;
            return null;
        }

        static string TryHash(string path, out string err)
        {
            err = null;
            try
            {
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read,
                    FileShare.Read | FileShare.Write | FileShare.Delete))
                using (SHA256 sha = SHA256.Create())
                {
                    byte[] buf = new byte[4 * 1024 * 1024];
                    int n;
                    while ((n = fs.Read(buf, 0, buf.Length)) > 0)
                    {
                        _bytesHashed += n;
                        sha.TransformBlock(buf, 0, n, null, 0);
                    }
                    sha.TransformFinalBlock(buf, 0, 0);
                    byte[] hh = sha.Hash;
                    StringBuilder sb = new StringBuilder(64);
                    for (int i = 0; i < hh.Length; i++) sb.Append(hh[i].ToString("x2"));
                    return sb.ToString();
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
                    if (r.Sha256 != null) sb.Append("\"sha256\":").Append(Json(r.Sha256)).Append(",");
                    else sb.Append("\"sha256\":null,");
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