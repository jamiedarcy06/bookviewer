param([switch]$Live, [switch]$Stop, [string]$Data = "", [string]$Venues = "pinnacle,polymarket_us,kalshi,polymarket,novig,betfair,ladbrokes,sportsbet,pointsbet,tab,tabtouch,betr,unibet,fourcasters", [string]$Address = "127.0.0.1:4100", [string]$Sports = "")
$ErrorActionPreference = "Stop"
$backendRoot = $PSScriptRoot
$repoRoot = Split-Path $backendRoot
$goCommand = Get-Command go -ErrorAction SilentlyContinue
$goBinary = if ($goCommand) { $goCommand.Source } else { Join-Path $repoRoot ".tools/go/bin/go.exe" }
if (!(Test-Path -LiteralPath $goBinary)) { throw "Install Go 1.23+ or place it in .tools/go." }
$env:GOCACHE = Join-Path $repoRoot ".tools/gocache"
$env:GOPATH = Join-Path $repoRoot ".tools/gopath"
Push-Location $backendRoot
try {
 if ($Stop) {
  $stopArguments = @("stop")
  if ($Data) { $stopArguments += @("-data", $Data) }
  & ./bin/bookviewer.exe @stopArguments
  if ($LASTEXITCODE -ne 0) { throw "Could not request shutdown" }
  return
 }
 New-Item -ItemType Directory -Force bin | Out-Null
 & $goBinary build -trimpath -o bin/bookviewer.exe ./cmd/bookviewer
 if ($LASTEXITCODE -ne 0) { throw "Go build failed" }
 $serverArguments = @("-addr", $Address, "-venues", $Venues)
 if ($Live) { $serverArguments += "-live" }
 if ($Data) { $serverArguments += @("-data", $Data) }
 if ($Sports) { $serverArguments += @("-sports", $Sports) }
 & ./bin/bookviewer.exe @serverArguments
 if ($LASTEXITCODE -ne 0) { throw "Backend exited with code $LASTEXITCODE" }
} finally { Pop-Location }
