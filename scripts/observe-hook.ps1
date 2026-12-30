# Read only a naturally started Hook under this Desktop server. Never start a Hook.
param([Parameter(Mandatory)][string]$Entry)
$ErrorActionPreference = 'Stop'
$proc = Get-CimInstance Win32_Process -Filter "ProcessId=$PID"
for ($depth = 0; $depth -lt 5 -and $proc.Name -ne 'codex.exe'; $depth++) {
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($proc.ParentProcessId)"
}
$desktop = Get-AppxPackage -Name '*.Codex' | Where-Object { $_.PublisherId -eq '2p2nqsd0c76g0' }
if (-not $desktop -or $proc.ExecutablePath -ne (Join-Path $desktop.InstallLocation 'app\resources\codex.exe')) {
    throw 'Not running under Codex Desktop'
}
$server = $proc.ProcessId
$scriptPath = [regex]::Escape([IO.Path]::GetFullPath($Entry))
$pattern = '^(?:"[^"]*\\python\.exe"|[^\s"]*python\.exe)\s+-I\s+-B\s+(?:"' + $scriptPath + '"|' + $scriptPath + ')$'
$deadline = [DateTime]::UtcNow.AddSeconds(50)
while ([DateTime]::UtcNow -lt $deadline) {
    $children = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%.exe' AND CommandLine LIKE '%pirten-handoff%handoff.py%'" -Property CommandLine,ParentProcessId,CreationDate
    foreach ($child in $children) {
        if (-not $child.CommandLine -or $child.CommandLine.Replace('/', '\') -notmatch $pattern) { continue }
        $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($child.ParentProcessId)"
        if ($parent.ParentProcessId -eq $server -and $parent.Name -in @('pwsh.exe','powershell.exe') -and
            $parent.CommandLine -like '*handoff.py*') {
            [pscustomobject]@{server=$server; started=([DateTimeOffset]$child.CreationDate).ToUnixTimeSeconds()} | ConvertTo-Json -Compress
            exit 0
        }
    }
    Start-Sleep -Milliseconds 80
}
throw 'No matching live Desktop Hook observed'
