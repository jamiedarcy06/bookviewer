param(
 [ValidateSet('start','stop','status')][string]$Action = 'status',
 [string]$Data = '',
 [int]$Interval = 300
)
$ErrorActionPreference = 'Stop'
# Same settings as every other launcher: the repository .env (data on G:, index on SSD).
$envFile = Join-Path (Split-Path $PSScriptRoot) '.env'
if (Test-Path -LiteralPath $envFile) {
 foreach ($line in Get-Content -LiteralPath $envFile) {
  if ($line -match '^\s*(BOOKVIEWER_GO_DATA|BOOKVIEWER_RESEARCH_DB)\s*=\s*(.+?)\s*$' -and -not [Environment]::GetEnvironmentVariable($Matches[1])) {
   [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2].Trim('"', "'"))
  }
 }
}
if (!$Data) {
 $Data = if ($env:BOOKVIEWER_GO_DATA) { $env:BOOKVIEWER_GO_DATA } elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'bookviewer-go/recordings' } else { Join-Path $PSScriptRoot 'data/recordings' }
}
$Data = [IO.Path]::GetFullPath($Data)
$researchRoot = Join-Path $Data 'research'
$pidFile = Join-Path $researchRoot 'worker.pid'
$repoRoot = Split-Path $PSScriptRoot
$scriptFile = Join-Path $repoRoot 'research/bookviewer_go.py'
$archiveFile = Join-Path $researchRoot 'archive.json'
$worker = $null
if (Test-Path -LiteralPath $pidFile) {
 $workerID = 0
 if ([int]::TryParse((Get-Content -LiteralPath $pidFile -Raw).Trim(), [ref]$workerID)) {
  $candidate = Get-CimInstance Win32_Process -Filter "ProcessId = $workerID"
  if ($candidate -and $candidate.CommandLine -and $candidate.CommandLine.Contains($scriptFile) -and $candidate.CommandLine.Contains($archiveFile)) { $worker = $candidate }
 }
}
if ($Action -eq 'status') {
 if ($worker) { Write-Output "Research worker running (PID $($worker.ProcessId))." } else { Write-Output 'Research worker stopped.' }
 if (Test-Path -LiteralPath $archiveFile) { Get-Item -LiteralPath $archiveFile | Select-Object LastWriteTime,Length,FullName }
 return
}
if ($Action -eq 'stop') {
 if ($worker) { Stop-Process -Id $worker.ProcessId; Write-Output 'Stopped research worker; published snapshot retained.' }
 return
}
if ($worker) { Write-Output "Research worker already running (PID $($worker.ProcessId))."; return }
if ($Interval -lt 60) { throw 'Interval must be at least 60 seconds.' }
New-Item -ItemType Directory -Force $researchRoot | Out-Null
$goCommand = Get-Command go -ErrorAction SilentlyContinue
$goBinary = if ($goCommand) { $goCommand.Source } else { Join-Path $repoRoot '.tools/go/bin/go.exe' }
if (!(Test-Path -LiteralPath $goBinary)) { throw 'Go 1.27+ is required to build the offline replay helper.' }
$env:GOCACHE = Join-Path $repoRoot '.tools/gocache'
$env:GOPATH = Join-Path $repoRoot '.tools/gopath'
$replayBinary = Join-Path $PSScriptRoot 'bin/research.exe'
New-Item -ItemType Directory -Force (Join-Path $PSScriptRoot 'bin') | Out-Null
Push-Location $PSScriptRoot
try {
 & $goBinary build -trimpath -o $replayBinary ./cmd/research
 if ($LASTEXITCODE -ne 0) { throw 'Offline replay helper build failed.' }
} finally { Pop-Location }
$pythonCommand = (Get-Command python -ErrorAction Stop).Source
# Only read-only ESPN requests and research files. This process never starts
# the archived Flask app or participates in Go collection/pricing/recording.
$workerArgs = @('-u', ('"' + $scriptFile + '"'), 'archive', '--data', ('"' + $Data + '"'), '--results', ('"' + (Join-Path $researchRoot 'results.json') + '"'), '--out', ('"' + $archiveFile + '"'), '--native', ('"' + $replayBinary + '"'), '--fetch-results', '--watch', $Interval)
if ($env:BOOKVIEWER_RESEARCH_DB) { $workerArgs += @('--database', ('"' + $env:BOOKVIEWER_RESEARCH_DB + '"')) }
$started = Start-Process -FilePath $pythonCommand -ArgumentList $workerArgs -WorkingDirectory $repoRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $researchRoot 'worker.log') -RedirectStandardError (Join-Path $researchRoot 'worker.error.log') -PassThru
$started.Id | Set-Content -LiteralPath $pidFile
if ($started.WaitForExit(1500)) { throw 'Research worker exited during startup; see research/worker.error.log.' }
Write-Output "Started independent research worker (PID $($started.Id))."
