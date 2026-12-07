param(
    [string]$SourceHome = '',
    [int]$Port = 5330,
    [switch]$NoBrowser
)
# Lance AgentWatch depuis ce depot : collecteur continu + console sur http://127.0.0.1:<Port>.
$ErrorActionPreference = 'Stop'
$repository = Split-Path -Parent $PSScriptRoot
$arguments = @('-m', 'agentwatch')
if ($SourceHome) { $arguments += @('--home', $SourceHome) }
$arguments += @('start', '--port', $Port)
if ($NoBrowser) { $arguments += '--no-browser' }
Push-Location -LiteralPath $repository
try { & python @arguments; exit $LASTEXITCODE }
finally { Pop-Location }
