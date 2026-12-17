
// collision-report.cs - preliminary dedup assessment from (possibly live) manifests.
//
// Reads every manifest-*.jsonl in a folder and reports the collision funnel:
// tier-1 size collisions, the four fingerprint coverage tiers (confirmed /
// head+tail / head-only / none), duplicate groups, candidate groups still
// awaiting stage B/C, projected archive size and pull time.
//
// Designed to run WHILE diskindexer --resolve is working: manifests are
// opened with FileShare.ReadWrite and torn/partial lines are skipped, so
// the report is always a valid snapshot of a moment in time.
//
// Fingerprint prefixes in the manifests (as written by diskindexer):
//   sha256:<hex>  fully hashed (stage C, a <=16KB file hashed whole by A, or a
//                 legacy 1.x record: full hash in fp, sha256 field null)
//   p64:<hex>     64KB head + 64KB tail (stage B) - probable duplicate
//   h16:<hex>     16KB head only (stage A) - candidate, stage B will split
//
// The grouping logic is validated against synthetic manifests with known
// ground truth (see DESIGN.md, T5). Records are parsed with tolerant regexes
// (compact or spaced JSON), NOT a JSON library, to keep the csc.exe build.
//
// Compile:
//   C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe /out:collision-report.exe collision-report.cs
// Run (default folder is the current directory):
//   collision-report.exe C:\Manifests

using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;

class CollisionReport
{
    sealed class Rec
    {
        public string Disk, Path, Key;
        public long Size;
        public int Kind;   // 0 none, 1 head(h16), 2 probable(p64), 3 confirmed(sha256)
    }

    static double GB(long bytes) { return bytes / 1073741824.0; }
    static double GBd(double bytes) { return bytes / 1073741824.0; }
    static double Hours(long bytes) { return GBd(bytes) * 1024.0 / 28.0 / 3600.0; }

    static void Main(string[] args)
    {
        string dir = args.Length > 0 ? args[0] : ".";
        Console.OutputEncoding = Encoding.UTF8;
        string[] files = Directory.GetFiles(dir, "manifest-*.jsonl");
        if (files.Length == 0)
        {
            Console.WriteLine("ERROR: no manifest-*.jsonl found in " + dir);
            Environment.Exit(1);
        }

        Regex rxSize = new Regex(@"""size"":\s*(\d+)");
        Regex rxPath = new Regex(@"""path"":\s*""((?:[^""\\]|\\.)*)""");
        Regex rxFp = new Regex(@"""fp"":\s*""((?:p64|h16|sha256):[0-9a-f]{16,})""");
        Regex rxSha = new Regex(@"""sha256"":\s*""([0-9a-f]{64})""");

        Dictionary<long, List<Rec>> sizeGroups = new Dictionary<long, List<Rec>>();
        Dictionary<string, bool> disks = new Dictionary<string, bool>();
        long total = 0, skipped = 0;

        foreach (string f in files)
        {
            string name = Path.GetFileName(f);                 // manifest-<label>-<stage>.jsonl
            string stem = name.Substring(0, name.Length - 6); // drop ".jsonl"
            string label = stem.Substring(9);                  // drop "manifest-"
            int cut = label.LastIndexOf('-');
            string disk = cut > 0 ? label.Substring(0, cut) : label;
            disks[disk] = true;

            using (FileStream fs = new FileStream(f, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            using (StreamReader sr = new StreamReader(fs, Encoding.UTF8))
            {
                string line;
                while ((line = sr.ReadLine()) != null)
                {
                    if (line.Length == 0 || line.IndexOf("\"_meta\"") >= 0) continue;
                    Match mS = rxSize.Match(line);
                    if (!mS.Success) { skipped++; continue; }  // torn mid-write line
                    long size = long.Parse(mS.Groups[1].Value);
                    Match mP = rxPath.Match(line);
                    string path = mP.Success ? mP.Groups[1].Value.Replace("\\\\", "\\") : "(?)";
                    Match mSh = rxSha.Match(line);
                    Match mF = rxFp.Match(line);
                    string key = null;
                    int kind = 0;
                    if (mSh.Success) { key = "sha256:" + mSh.Groups[1].Value; kind = 3; }
                    else if (mF.Success)
                    {
                        key = mF.Groups[1].Value;
                        kind = key.StartsWith("p64:") ? 2 : (key.StartsWith("h16:") ? 1 : 3);
                    }

                    Rec r = new Rec();
                    r.Disk = disk; r.Path = path; r.Size = size; r.Key = key; r.Kind = kind;
                    total++;

                    List<Rec> g;
                    if (!sizeGroups.TryGetValue(size, out g))
                        sizeGroups[size] = g = new List<Rec>();
                    g.Add(r);
                }
            }
        }

        // tier-1 funnel + four-tier coverage (unique-size files are never
        // fingerprinted by design; they are not "unresolved")
        long collF = 0, collB = 0, singF = 0, singB = 0;
        long kNone = 0, kHead = 0, kProb = 0, kConf = 0;
        foreach (List<Rec> g in sizeGroups.Values)
        {
            long sum = 0;
            foreach (Rec r in g) sum += r.Size;
            if (g.Count >= 2)
            {
                collF += g.Count; collB += sum;
                foreach (Rec r in g)
                {
                    if (r.Kind == 3) kConf++;
                    else if (r.Kind == 2) kProb++;
                    else if (r.Kind == 1) kHead++;
                    else kNone++;
                }
            }
            else { singF++; singB += sum; }
        }

        // duplicate groups (probable/confirmed) and candidate groups (head-only)
        Dictionary<string, List<Rec>> fpGroups = new Dictionary<string, List<Rec>>();
        Dictionary<string, List<Rec>> candGroups = new Dictionary<string, List<Rec>>();
        foreach (List<Rec> g in sizeGroups.Values)
            foreach (Rec r in g)
            {
                if (r.Key == null) continue;
                Dictionary<string, List<Rec>> tgt = (r.Kind >= 2) ? fpGroups : candGroups;
                List<Rec> fg;
                if (!tgt.TryGetValue(r.Key, out fg))
                    tgt[r.Key] = fg = new List<Rec>();
                fg.Add(r);
            }

        long dupG = 0, dupF = 0, dupB = 0, winB = 0, confG = 0, probG = 0;
        long pairs = 0, trios = 0, fourTen = 0, eleven = 0;
        long sameNameG = 0, crossDiskG = 0, biggestN = 0;
        string biggestPath = "";
        foreach (KeyValuePair<string, List<Rec>> kv in fpGroups)
        {
            List<Rec> g = kv.Value;
            if (g.Count < 2) continue;
            dupG++; dupF += g.Count; dupB += g[0].Size * g.Count; winB += g[0].Size;
            if (kv.Key.StartsWith("sha256:")) confG++; else probG++;
            if (g.Count == 2) pairs++;
            else if (g.Count == 3) trios++;
            else if (g.Count <= 10) fourTen++;
            else eleven++;
            if (g.Count > biggestN) { biggestN = g.Count; biggestPath = g[0].Path; }

            Dictionary<string, bool> names = new Dictionary<string, bool>();
            Dictionary<string, bool> dk = new Dictionary<string, bool>();
            foreach (Rec r in g)
            {
                int bs = r.Path.LastIndexOf('\\');
                string fn = (bs >= 0 ? r.Path.Substring(bs + 1) : r.Path).ToLowerInvariant();
                names[fn] = true;
                dk[r.Disk] = true;
            }
            if (names.Count < g.Count) sameNameG++;
            if (dk.Count > 1) crossDiskG++;
        }

        long candG = 0, candF = 0, candB = 0, candWinB = 0;
        foreach (List<Rec> g in candGroups.Values)
        {
            if (g.Count < 2) continue;
            candG++; candF += g.Count; candB += g[0].Size * g.Count; candWinB += g[0].Size;
        }

        long archiveNow = winB + singB;
        long archiveOpt = archiveNow + candWinB;
        double elimNow = dupB - winB;
        double elimOpt = elimNow + (candB - candWinB);

        Console.WriteLine("=== collision-report: preliminary dedup assessment ===");
        Console.WriteLine("manifests: {0} files, {1:N0} records, {2} disks (skipped {3:N0} torn/meta lines)",
                          files.Length, total, disks.Count, skipped);
        Console.WriteLine();
        Console.WriteLine("Tier 1 - size collisions:      {0,12:N0} files  {1,10:0.0} GB", collF, GB(collB));
        Console.WriteLine("        unique sizes:          {0,12:N0} files  {1,10:0.0} GB", singF, GB(singB));
        Console.WriteLine();
        Console.WriteLine("Fingerprint coverage on colliders ({0:N0}):", collF);
        Console.WriteLine("  confirmed full hash (stage C):   {0,10:N0}  ({1:0}%)", kConf, 100.0 * kConf / Math.Max(1, collF));
        Console.WriteLine("  head+tail probable (stage B):    {0,10:N0}  ({1:0}%)", kProb, 100.0 * kProb / Math.Max(1, collF));
        Console.WriteLine("  head only, candidate (stage A):  {0,10:N0}  ({1:0}%)", kHead, 100.0 * kHead / Math.Max(1, collF));
        Console.WriteLine("  no fingerprint yet:               {0,10:N0}  ({1:0}%)", kNone, 100.0 * kNone / Math.Max(1, collF));
        Console.WriteLine();
        Console.WriteLine("Duplicate groups (probable + confirmed): {0:N0} groups, {1:N0} files, {2:0.0} GB",
                          dupG, dupF, GB(dupB));
        Console.WriteLine("  confirmed (full hash): {0:N0}   probable (head+tail): {1:N0}", confG, probG);
        Console.WriteLine("  shape: pairs {0:N0} / trios {1:N0} / 4-10 {2:N0} / 11+ {3:N0}; biggest: {4:N0} copies ({5})",
                          pairs, trios, fourTen, eleven, biggestN, biggestPath);
        Console.WriteLine("  same-name inside groups: {0:N0} ({1:0}%)   cross-disk groups: {2:N0} ({3:0}%)",
                          sameNameG, 100.0 * sameNameG / Math.Max(1, dupG),
                          crossDiskG, 100.0 * crossDiskG / Math.Max(1, dupG));
        Console.WriteLine();
        Console.WriteLine("Candidate groups (same size + head, awaiting stage B): {0:N0} groups, {1:N0} files, {2:0.0} GB",
                          candG, candF, GB(candB));
        Console.WriteLine("  stage B is splitting these right now; those whose tails differ fall out as unique.");
        Console.WriteLine();
        Console.WriteLine("Projection:");
        Console.WriteLine("  archive now (unique + resolved winners):   {0:0.0} GB -> pull ~{1:0.0} h at 28 MB/s",
                          GB(archiveNow), Hours(archiveNow));
        Console.WriteLine("  optimistic (all candidates confirm too):   {0:0.0} GB -> pull ~{1:0.0} h at 28 MB/s",
                          GB(archiveOpt), Hours(archiveOpt));
        Console.WriteLine("  duplication eliminated: {0:0.0} GB now, {1:0.0} GB if all candidates confirm",
                          GBd(elimNow), GBd(elimOpt));
        Console.WriteLine();
        Console.WriteLine("Note: 'probable' groups need stage C to confirm; 'candidate' groups need");
        Console.WriteLine("stage B to split. Rerun any time for a fresh snapshot.");
    }
}
