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
    # Short callbacks can exit before a second query. Match both ends of the
    # process tree in one enumeration and reject mismatched or recycled PIDs.
    $snapshot = @(Get-CimInstance Win32_Process -Filter "(Name LIKE 'python%.exe' OR Name='pwsh.exe' OR Name='powershell.exe') AND CommandLine LIKE '%handoff.py%'" -Property Name,CommandLine,ProcessId,ParentProcessId,CreationDate)
    $parents = @{}
    foreach ($p in $snapshot) {
        if ($p.Name -in @('pwsh.exe','powershell.exe') -and $p.ParentProcessId -eq $server -and
            $p.CommandLine -like '*handoff.py*' -and $p.CreationDate) {
            $parents[[string]$p.ProcessId] = $p
        }
    }
    foreach ($child in $snapshot) {
        if ($child.Name -notlike 'python*.exe' -or -not $child.CreationDate -or
            -not $child.CommandLine -or $child.CommandLine.Replace('/', '\') -notmatch $pattern) { continue }
        $parent = $parents[[string]$child.ParentProcessId]
        if ($parent -and $parent.CreationDate -le $child.CreationDate) {
            [pscustomobject]@{server=$server; started=([DateTimeOffset]$child.CreationDate).ToUnixTimeSeconds()} | ConvertTo-Json -Compress
            exit 0
        }
    }
    Start-Sleep -Milliseconds 35
}
throw 'No matching live Desktop Hook observed'
