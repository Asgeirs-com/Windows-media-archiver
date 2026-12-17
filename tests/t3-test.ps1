
# t3-test.ps1 — automatic T3 test for diskindexer.exe (RESOLVE mode)
#
# Builds TWO synthetic disks with known duplicates (small trio + a >128KB
# cross-disk pair + cross-disk empty files), enumerates both, runs
#   --resolve   once (must confirm everything, exit 0),
# then again with a manifest for a NON-EXISTENT disk (must report pending,
# exit 1, leave that disk's records untouched).
#
# Verifies the three-tier contract:
#   - small collision files get their FULL sha256 for free (fp = "sha256:...")
#   - large collision files get a p64 partial fingerprint, then a full sha256
#   - empty files get the empty-input sha256 constant WITHOUT being read
#   - unique-size files are never opened (fp/sha stay null)
#   - resume: a second resolve reuses previous fingerprints instead of re-reading
#
# How to run (repo layout: this script in tests\, indexer in indexer\):
#
#   powershell -ExecutionPolicy Bypass -File tests\t3-test.ps1

param(
    [string]$Indexer = "",
    [string]$RootA   = "C:\T3a",
    [string]$RootB   = "C:\T3b",
    [string]$Out     = "C:\T3out",
    [string]$LabelA  = "mydisk3a",
    [string]$LabelB  = "mydisk3b",
    [switch]$Keep
)

$candidates = @(
    $Indexer,
    (Join-Path $PSScriptRoot "..\indexer\diskindexer.exe"),
    ".\diskindexer.exe"
)
$exe = $candidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $exe) {
    Write-Host "ERROR: diskindexer.exe not found. Pass -Indexer with the full path." -ForegroundColor Red
    exit 2
}

$pass = 0; $fail = 0
function Check($ok, $name) {
    if ($ok) { Write-Host "  PASS  $name" -ForegroundColor Green; $script:pass++ }
    else     { Write-Host "  FAIL  $name" -ForegroundColor Red;   $script:fail++ }
}
function Recs($path) {
    @(Get-Content -Encoding UTF8 $path | Select-Object -Skip 1 | ForEach-Object { $_ | ConvertFrom-Json })
}

$EMPTY_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

# ---------------------------------------------------------------- fixture: two disks
Write-Host "1. Building two fixture disks ($RootA, $RootB) ..."
foreach ($p in @($RootA, $RootB, $Out)) {
    if (Test-Path $p) { Remove-Item -Recurse -Force $p }
}
New-Item -ItemType Directory -Force -Path "$RootA\pics", "$RootA\big", "$RootB\backup", "$RootB\pics", "$RootB\other" | Out-Null

$ae = [char]0x00E6; $oe = [char]0x00F8; $aa = [char]0x00E5
$photo = "FAKE-JPG-BYTES 0123456789 ABCDEFGHIJ"     # 36 bytes: small collision trio
[IO.File]::WriteAllText("$RootA\pics\IMG_001.jpg",       $photo)
[IO.File]::WriteAllText("$RootA\pics\IMG_001_copy.jpg",   $photo)
[IO.File]::WriteAllText("$RootA\pics\bild $ae$oe$aa.jpg", $photo)
[IO.File]::WriteAllText("$RootA\pics\unique.jpg", "UNIQUE-PHOTO-DIFFERENT-LENGTH")
[IO.File]::WriteAllText("$RootA\pics\empty.jpg", "")
[IO.File]::WriteAllText("$RootB\pics\empty2.jpg", "")

$big = New-Object byte[] (300KB)                      # 307200 bytes: > 128KB => p64 tier
for ($i = 0; $i -lt $big.Length; $i++) { $big[$i] = $i % 256 }
[IO.File]::WriteAllBytes("$RootA\big\big1.jpg", $big)
[IO.File]::WriteAllBytes("$RootB\backup\big2.jpg", $big)   # same content, OTHER disk

[IO.File]::WriteAllText("$RootB\other\clip.mov", "FAKE-MOV")

# ---------------------------------------------------------------- enumerate both
Write-Host "2. Enumerating both disks ..."
$enumA = (& $exe $RootA $Out $LabelA 2>&1 | Out-String)
Check ($LASTEXITCODE -eq 0) "enumerate disk A exit 0"
Check ($enumA -match "diskindexer 1\.6") "exe is the expected build (1.6)"
$null = (& $exe $RootB $Out $LabelB 2>&1 | Out-String)
Check ($LASTEXITCODE -eq 0) "enumerate disk B exit 0"

# ---------------------------------------------------------------- resolve run 1
Write-Host "3. Resolving (both disks attached) ..."
$resolve1 = (& $exe --resolve $Out 2>&1 | Out-String)
Write-Host $resolve1
Check ($LASTEXITCODE -eq 0) "resolve exit 0 (nothing pending)"
Check ($resolve1 -match "Duplicate groups: 3") "3 duplicate groups found (trio, big pair, empty pair)"
Check ($resolve1 -match "share identical names") "name-match statistic printed"
Check (-not (Test-Path (Join-Path $Out "resolve-errors.txt"))) "no resolve-errors file created (clean run)"

# ---------------------------------------------------------------- verify manifests
Write-Host "4. Verifying resolved manifests ..."

$aPhotos = Recs (Join-Path $Out "manifest-$LabelA-photos.jsonl")
$bPhotos = Recs (Join-Path $Out "manifest-$LabelB-photos.jsonl")
$bClips  = Recs (Join-Path $Out "manifest-$LabelB-clips.jsonl")

# small trio: full sha for free, equal to an independent hash
$shaX = (Get-FileHash -Algorithm SHA256 "$RootA\pics\IMG_001.jpg").Hash.ToLower()
$trio = @($aPhotos | Where-Object { $_.size -eq $photo.Length })
Check ($trio.Count -eq 3) "trio kept together (3 records)"
Check ((@($trio | ForEach-Object { $_.fp } | Select-Object -Unique).Count -eq 1) -and
       $trio[0].fp -eq "sha256:$shaX") "small files fully hashed for free (fp=sha256:..., matches Get-FileHash)"
Check ((@($trio | ForEach-Object { $_.sha256 } | Select-Object -Unique).Count -eq 1) -and
       $trio[0].sha256 -eq $shaX) "small trio sha256 confirmed"

# large cross-disk pair: p64 fingerprint + full hash confirmation
$shaZ = (Get-FileHash -Algorithm SHA256 "$RootA\big\big1.jpg").Hash.ToLower()
$big1 = $aPhotos | Where-Object { $_.path -eq "big\big1.jpg" }
$big2 = $bPhotos | Where-Object { $_.path -eq "backup\big2.jpg" }
Check ($big1 -and $big1.fp -match "^p64:[0-9a-f]{64}$") "big1 fingerprint is p64 (partial)"
Check ($big2 -and $big2.fp -eq $big1.fp) "big2 (other disk) has the SAME p64 fingerprint"
Check ($big1.sha256 -eq $shaZ -and $big2.sha256 -eq $shaZ) "big pair full-hash confirmed on both disks"

# empty files: constant sha, never read, across disks
$emp1 = $aPhotos | Where-Object { $_.path -eq "pics\empty.jpg" }
$emp2 = $bPhotos | Where-Object { $_.path -eq "pics\empty2.jpg" }
Check ($emp1 -and $emp2 -and $emp1.sha256 -eq $EMPTY_SHA -and $emp2.sha256 -eq $EMPTY_SHA) "cross-disk empty files share the empty-input sha256 (never read)"

# unique-size files: never touched
$uniq = $aPhotos | Where-Object { $_.path -eq "pics\unique.jpg" }
$clip = $bClips  | Where-Object { $_.path -eq "other\clip.mov" }
Check ($uniq -and $uniq.fp -eq $null -and $uniq.sha256 -eq $null) "unique-size file never opened"
Check ($clip -and $clip.fp -eq $null -and $clip.sha256 -eq $null) "unique-size clip never opened"

# ---------------------------------------------------------------- resolve run 2: pending disk
Write-Host "5. Resolve with a detached disk's manifest (pending path) ..."
$fake = @(
    '{"_meta":1,"disk":"Z-DEADBEEF","drive":"Z:","root":"C:\\T3missing","stage":"photos","scanned":"2026-12-17T00:00:00Z"}',
    '{"stage":"photos","path":"x\\one.jpg","ext":"jpg","size":123,"mtime":"2020-01-01T00:00:00Z","fp":null,"sha256":null,"err":null}',
    '{"stage":"photos","path":"x\\two.jpg","ext":"jpg","size":123,"mtime":"2020-01-01T00:00:00Z","fp":null,"sha256":null,"err":null}'
)
[IO.File]::WriteAllLines((Join-Path $Out "manifest-Z-DEADBEEF-photos.jsonl"), $fake)

$resolve2 = (& $exe --resolve $Out 2>&1 | Out-String)
Check ($LASTEXITCODE -eq 1) "resolve exit 1 when a disk is pending"
Check ($resolve2 -match "Z-DEADBEEF.*pending") "pending disk reported by label"
Check ($resolve2 -match "reused") "resume: attached disks reuse fingerprints instead of re-reading"

$fakeRecs = Recs (Join-Path $Out "manifest-Z-DEADBEEF-photos.jsonl")
Check (@($fakeRecs | Where-Object { $_.fp -ne $null -or $_.sha256 -ne $null }).Count -eq 0) "detached disk's records left untouched"

# ---------------------------------------------------------------- summary
Write-Host ""
if ($fail -eq 0) {
    Write-Host "T3 PASSED: $pass checks passed. Resolve mode verified: ready for the real multi-disk inventory." -ForegroundColor Green
    if ($Keep) {
        Write-Host "Fixtures and output kept for inspection: $RootA, $RootB, $Out"
    } else {
        Remove-Item -Recurse -Force $RootA, $RootB, $Out -ErrorAction SilentlyContinue
        Write-Host "Cleaned up $RootA, $RootB and $Out. (Pass -Keep to keep them.)"
    }
    exit 0
} else {
    Write-Host "T3 FAILED: $fail check(s) failed. Artifacts kept in $RootA, $RootB, $Out for inspection." -ForegroundColor Red
    Write-Host "Paste this whole output back into the chat."
    exit 1
}
