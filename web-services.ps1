param(
    [ValidateSet('start','status','stop')]
    [string]$Action = 'status'
)
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv-otel/Scripts/python.exe'
if (!(Test-Path -LiteralPath $python)) {
    $python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
}
foreach ($service in @(
    @{Name='main'; Port=8000},
    @{Name='auth_service'; Port=8201},
    @{Name='web_bff'; Port=8200}
)) {
    $name = $service.Name
    $port = $service.Port
    $arguments = "-B -m uvicorn ${name}:app --host 127.0.0.1 --port $port --no-access-log --app-dir `"$PSScriptRoot`""
    $workers = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.EndsWith($arguments, [StringComparison]::OrdinalIgnoreCase) })
    $listener = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    if ($Action -eq 'start' -and !$workers.Count -and !$listener) {
        $log = Join-Path $env:TEMP "cadence-$name"
        $proc = Start-Process -FilePath $python -WorkingDirectory $PSScriptRoot -ArgumentList $arguments -WindowStyle Hidden -PassThru -RedirectStandardOutput "$log.out.log" -RedirectStandardError "$log.err.log"
        for ($n=0; $n -lt 30; $n++) {
            if ($proc.WaitForExit(500)) { throw "Check $log.err.log" }
            if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {break}
        }
        if ($n -ge 30) {throw "Startup timeout. Check $log.err.log"}
        Write-Output "$name ready on $port"
    } elseif ($Action -eq 'stop') {
        foreach ($worker in $workers) {
            $process = Get-Process -Id $worker.ProcessId -ErrorAction SilentlyContinue
            if ($process -and [Math]::Abs(($process.StartTime - $worker.CreationDate).TotalSeconds) -lt 1) {
                Stop-Process -InputObject $process
            }
        }
    } elseif ($listener -and $workers.Count) {
        Write-Output "$name listening on $port"
    } elseif ($listener) {
        Write-Output "Port $port occupied by an unmanaged process"
    } else {
        Write-Output "$name not listening on $port"
    }
}
