# t2-test.ps1 — fully automatic T2 test for diskindexer.exe
#
# Creates a synthetic fixture folder, runs the indexer twice (second run proves
# the crash-resume mechanism), then verifies every pass criterion from DESIGN.md.
#
# How to run (repo layout: this script in tests\, indexer in indexer\):
#
#   powershell -ExecutionPolicy Bypass -File tests\t2-test.ps1
#
# diskindexer.exe is located by: the -Indexer argument if given, then
# ..\indexer\ relative to this script's own folder, then the current directory.
#
# No real photos needed: all "jpg" files are fake deterministic bytes.
# The Norwegian filename is built from code points, so the script works no
# matter what encoding the .ps1 file was saved with.

param(
    [string]$Indexer = "",
    [string]$Root    = "C:\T2",
    [string]$Out     = "C:\T2out",
    [string]$Label   = "mydisk",
    [switch]$Keep                # keep fixture and output folders for inspection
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

# ---------------------------------------------------------------- fixture
Write-Host "1. Building fixture in $Root ..."
foreach ($p in @($Root, $Out)) {
    if (Test-Path $p) { Remove-Item -Recurse -Force $p }
}
New-Item -ItemType Directory -Force -Path "$Root\pics", "$Root\backup", "$Root\stuff" | Out-Null

# Norwegian filename built from code points: ae oe aa (mojibake-proof)
$ae = [char]0x00E6; $oe = [char]0x00F8; $aa = [char]0x00E5
$norskNavn = "bild $ae$oe$aa.jpg"

$photo = "FAKE-JPG-BYTES 0123456789 ABCDEFGHIJ"     # identical bytes in three files
[IO.File]::WriteAllText("$Root\pics\IMG_001.jpg",        $photo)
[IO.File]::WriteAllText("$Root\backup\IMG_001_copy.jpg",  $photo)
[IO.File]::WriteAllText("$Root\pics\$norskNavn",          $photo)
[IO.File]::WriteAllText("$Root\pics\unique.jpg", "UNIQUE-PHOTO-DIFFERENT-LENGTH")   # unique size
[IO.File]::WriteAllText("$Root\pics\empty.jpg", "")        # zero-byte pair
[IO.File]::WriteAllText("$Root\backup\empty2.jpg", "")
[IO.File]::WriteAllText("$Root\stuff\clip.mov", "FAKE-MOV")                        # stage: clips
[IO.File]::WriteAllText("$Root\stuff\screenshot.png", "NOT A CAMERA")              # must be ignored
[IO.File]::WriteAllText("$Root\stuff\meme.webp", "IGNORED")
[IO.File]::WriteAllText("$Root\stuff\holiday.mkv", "IGNORED")
[IO.File]::WriteAllText("$Root\stuff\notes.txt", "IGNORED")

# ---------------------------------------------------------------- run 1
Write-Host "2. Running indexer (fresh) ..."
$run1 = (& $exe $Root $Out $Label 2>&1 | Out-String)
Write-Host $run1
Check ($LASTEXITCODE -eq 0) "indexer exit code 0"

# ---------------------------------------------------------------- run 2 (resume)
Write-Host "3. Running indexer again (resume check) ..."
$run2 = (& $exe $Root $Out $Label 2>&1 | Out-String)
Check ($run2 -match "Resuming: \d+ previously hashed files") "resume: second run skips already-hashed files"

# ---------------------------------------------------------------- verify
Write-Host "4. Verifying manifests ..."

$photosPath = Join-Path $Out "manifest-$Label-photos.jsonl"
$clipsPath  = Join-Path $Out "manifest-$Label-clips.jsonl"
$errPath    = Join-Path $Out "errors-$Label.txt"

$photos = @(Get-Content -Encoding UTF8 $photosPath | ForEach-Object { $_ | ConvertFrom-Json })
$clips  = @(Get-Content -Encoding UTF8 $clipsPath  | ForEach-Object { $_ | ConvertFrom-Json })

Check ($photos.Count -eq 6) "photos manifest has 6 records (got $($photos.Count))"
Check ($clips.Count -eq 1 -and $clips[0].ext -eq "mov" -and $clips[0].sha256 -eq $null) "clips manifest has only clip.mov, unhashed"

Check (-not (Test-Path (Join-Path $Out "manifest-$Label-archives.jsonl"))) "no archives manifest (stage disabled)"

$ignored = @($photos + $clips) | Where-Object { $_.path -match "screenshot|meme|notes|holiday" }
Check ($ignored.Count -eq 0) "ignored files absent (png/webp/mkv/txt)"

# duplicate trio: identical sha256, matching an independent hash of the file
$dupes = @($photos | Where-Object { $_.size -eq $photo.Length })
$expectedSha = (Get-FileHash -Algorithm SHA256 "$Root\pics\IMG_001.jpg").Hash.ToLower()
Check ($dupes.Count -eq 3) "size-collision group has 3 records (got $($dupes.Count))"
Check (($dupes | Select-Object -ExpandProperty sha256 -Unique).Count -eq 1 -and
       $dupes[0].sha256 -eq $expectedSha) "all 3 duplicates share the correct sha256 (independently computed)"

# zero-byte files: constant empty-hash, never read
$empties = @($photos | Where-Object { $_.size -eq 0 })
Check ($empties.Count -eq 2 -and
       (@($empties | ForEach-Object { $_.sha256 } | Select-Object -Unique).Count -eq 1) -and
       $empties[0].sha256 -eq "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855") `
       "empty files share the empty-input sha256 without being read"

# unique size => no hash needed
$uniq = $photos | Where-Object { $_.path -eq "pics\unique.jpg" }
Check ($uniq -and $uniq.sha256 -eq $null) "unique-size file has sha256 null"

# Norwegian filename survives intact
$norsk = $photos | Where-Object { $_.path -eq "pics\$norskNavn" }
Check ($norsk -ne $null) "Norwegian filename intact in manifest ($norskNavn)"

# error log empty
Check ((Test-Path $errPath) -and ((Get-Item $errPath).Length -eq 0)) "errors file exists and is empty"

# ---------------------------------------------------------------- summary
Write-Host ""
if ($fail -eq 0) {
    Write-Host "T2 PASSED: $pass checks passed. diskindexer.exe is ready for real disks." -ForegroundColor Green
    if ($Keep) {
        Write-Host "Fixture and output kept for inspection: $Root, $Out"
    } else {
        Remove-Item -Recurse -Force $Root, $Out -ErrorAction SilentlyContinue
        Write-Host "Cleaned up $Root and $Out. (Pass -Keep to keep them next time.)"
    }
    exit 0
} else {
    Write-Host "T2 FAILED: $fail check(s) failed. Artifacts kept in $Root and $Out for inspection." -ForegroundColor Red
    Write-Host "Paste this whole output back into the chat."
    exit 1
}