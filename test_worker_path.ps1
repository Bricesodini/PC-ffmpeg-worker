param(
    [string]$WorkerUrl = "http://127.0.0.1:8098",
    [string]$FilePath = "\\NAS\Video_editing\Review\Safari\2026_07\test.mp4"
)

$ErrorActionPreference = "Stop"

$body = @{ file_path = $FilePath } | ConvertTo-Json -Compress

Write-Host "Testing /thumb/path..."
$thumb = Invoke-WebRequest -Uri "$WorkerUrl/thumb/path?seek=1&max_width=320&max_height=180" -Method Post -ContentType "application/json" -Body $body -OutFile "test_thumb.jpg"
$thumbInfo = Get-Item .\test_thumb.jpg
Write-Host ("thumb: status=200 size={0} bytes" -f $thumbInfo.Length)

Write-Host "Testing /scrub/path..."
$scrub = Invoke-WebRequest -Uri "$WorkerUrl/scrub/path?duration=5&frame_count=10&tile_width=320&tile_height=180&fmt=webp" -Method Post -ContentType "application/json" -Body $body -OutFile "test_scrub.webp"
$scrubInfo = Get-Item .\test_scrub.webp
Write-Host ("scrub: status=200 size={0} bytes" -f $scrubInfo.Length)

Write-Host "Done."
