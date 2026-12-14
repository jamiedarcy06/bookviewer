param(
 [ValidateSet('start','stop','restart','status')][string]$Action = 'status',
 [string]$Data = '',
 [string]$Venues = 'pinnacle,polymarket_us,kalshi,polymarket,novig,betfair,ladbrokes,sportsbet,pointsbet,tab,tabtouch,betr,unibet,fourcasters',
 [string]$Address = '127.0.0.1:4100',
 [string]$Sports = ''
)
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path $PSScriptRoot
$operationArgs = @((Join-Path $repoRoot 'scripts/go_operations.py'), $Action, '--url', "http://$Address", '--venues', $Venues)
if ($Action -eq 'start') { $operationArgs += '--build' }
if ($Data) { $operationArgs += @('--data', $Data) }
if ($Sports) { $operationArgs += @('--sports', $Sports) }
& python @operationArgs
if ($LASTEXITCODE -ne 0) { throw 'Operation failed; see output and DATA/operations logs' }
