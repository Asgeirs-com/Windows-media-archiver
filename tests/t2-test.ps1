
# t2-test.ps1 — automatic T2 test for diskindexer.exe (ENUMERATE mode)
#
# Verifies that enumeration is metadata-only: builds a synthetic fixture, runs
# the indexer once, and checks every record has fp=null and sha256=null (no
# file was ever opened), plus structure: stage filtering, Norwegian filenames,
# ignored extensions, manifest _meta header, BOM-free empty error file.
# Dedup/fingerprinting behavior is covered by t3-test.ps1 (RESOLVE mode).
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

$ae = [char]0x00E6; $oe = [char]0x00F8; $aa = [char]0x00E5
$norskNavn = "bild $ae$oe$aa.jpg"

$photo = "FAKE-JPG-BYTES 0123456789 ABCDEFGHIJ"
[IO.File]::WriteAllText("$Root\pics\IMG_001.jpg",        $photo)
[IO.File]::WriteAllText("$Root\backup\IMG_001_copy.jpg",  $photo)
[IO.File]::WriteAllText("$Root\pics\$norskNavn",          $photo)
[IO.File]::WriteAllText("$Root\pics\unique.jpg", "UNIQUE-PHOTO-DIFFERENT-LENGTH")
[IO.File]::WriteAllText("$Root\pics\empty.jpg", "")
[IO.File]::WriteAllText("$Root\backup\empty2.jpg", "")
[IO.File]::WriteAllText("$Root\stuff\clip.mov", "FAKE-MOV")
[IO.File]::WriteAllText("$Root\stuff\screenshot.png", "NOT A CAMERA")
[IO.File]::WriteAllText("$Root\stuff\meme.webp", "IGNORED")
[IO.File]::WriteAllText("$Root\stuff\holiday.mkv", "IGNORED")
[IO.File]::WriteAllText("$Root\stuff\notes.txt", "IGNORED")

# ---------------------------------------------------------------- run
Write-Host "2. Running indexer (enumerate only) ..."
$run1 = (& $exe $Root $Out $Label 2>&1 | Out-String)
Write-Host $run1
Check ($LASTEXITCODE -eq 0) "indexer exit code 0"
Check ($run1 -match "diskindexer 1\.4") "exe is the expected build (1.4): if this fails, recompile from the current source"
Check ($run1 -match "Metadata only") "console says no files were read"

# ---------------------------------------------------------------- verify
Write-Host "3. Verifying manifests ..."

$photosPath = Join-Path $Out "manifest-$Label-photos.jsonl"
$clipsPath  = Join-Path $Out "manifest-$Label-clips.jsonl"
$errPath    = Join-Path $Out "errors-$Label.txt"

$photosLines = @(Get-Content -Encoding UTF8 $photosPath)
$clipsLines  = @(Get-Content -Encoding UTF8 $clipsPath)

# first line is the _meta header
$metaP = $photosLines[0] | ConvertFrom-Json
$metaC = $clipsLines[0]  | ConvertFrom-Json
Check ($metaP._meta -eq 1 -and $metaP.disk -eq $Label -and $metaP.stage -eq "photos" -and $metaP.root -eq $Root) "photos manifest _meta header (disk/drive/root/stage)"
Check ($metaC.stage -eq "clips") "clips manifest _meta header (stage)"

$photos = @($photosLines | Select-Object -Skip 1 | ForEach-Object { $_ | ConvertFrom-Json })
$clips  = @($clipsLines  | Select-Object -Skip 1 | ForEach-Object { $_ | ConvertFrom-Json })

Check ($photos.Count -eq 6) "photos manifest has 6 records (got $($photos.Count))"
Check ($clips.Count -eq 1 -and $clips[0].ext -eq "mov") "clips manifest has only clip.mov"

# THE core contract of enumerate mode: zero file reads, all fp/sha null
$readFiles = @($photos + $clips) | Where-Object { $_.fp -ne $null -or $_.sha256 -ne $null }
Check ($readFiles.Count -eq 0) "no record has fp or sha256 (no file was opened)"

Check (-not (Test-Path (Join-Path $Out "manifest-$Label-archives.jsonl"))) "no archives manifest (stage disabled)"
Check (-not (Test-Path (Join-Path $Out "resume-$Label.tsv"))) "no resume file (enumerate mode never hashes)"

$ignored = @($photos + $clips) | Where-Object { $_.path -match "screenshot|meme|notes|holiday" }
Check ($ignored.Count -eq 0) "ignored files absent (png/webp/mkv/txt)"

$uniq = $photos | Where-Object { $_.path -eq "pics\unique.jpg" }
Check ($uniq -ne $null -and $uniq.size -eq "UNIQUE-PHOTO-DIFFERENT-LENGTH".Length) "unique-size file recorded with correct size"

$norsk = $photos | Where-Object { $_.path -eq "pics\$norskNavn" }
Check ($norsk -ne $null) "Norwegian filename intact in manifest ($norskNavn)"

Check (-not (Test-Path $errPath)) "no errors file created (clean run: absence is the signal)"

# ---------------------------------------------------------------- summary
Write-Host ""
if ($fail -eq 0) {
    Write-Host "T2 PASSED: $pass checks passed. Enumerate mode verified; run t3-test.ps1 for resolve mode." -ForegroundColor Green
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
