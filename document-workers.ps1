# Run from the backend Python environment. Manage only helpers launched by this script.
param(
    [ValidateSet('start', 'status', 'stop')]
    [string]$Action = 'status'
)
$ErrorActionPreference = 'Stop'
$python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
foreach ($item in @(
    @{ Name = 'publish'; Script = 'document_worker.py'; Args = ' publish' },
    @{ Name = 'index'; Script = 'document_worker.py'; Args = ' index' },
    @{ Name = 'vectors'; Script = 'vector_worker.py'; Args = '' }
)) {
    $path = Join-Path $PSScriptRoot $item.Script
    $arguments = '-B -u "' + $path + '"' + $item.Args
    $found = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.EndsWith($arguments, [StringComparison]::OrdinalIgnoreCase) })
    $name = $item.Name
    if ($Action -eq 'start' -and !$found.Count) {
        $log = Join-Path $env:TEMP "cadence-$name"
        $child = Start-Process -FilePath $python -WorkingDirectory $PSScriptRoot -ArgumentList $arguments -WindowStyle Hidden -PassThru -RedirectStandardOutput "$log.out.log" -RedirectStandardError "$log.err.log"
        if ($child.WaitForExit(1200)) { throw "Worker exited. Check $log.err.log" }
        Write-Output "$name started (PID $($child.Id))"
    } elseif ($Action -eq 'stop') {
        foreach ($worker in $found) {
            $process = Get-Process -Id $worker.ProcessId -ErrorAction SilentlyContinue
            if ($process -and [Math]::Abs(($process.StartTime - $worker.CreationDate).TotalSeconds) -lt 1) {
                Stop-Process -InputObject $process
                Write-Output "$name stopped (PID $($worker.ProcessId))"
            }
        }
    } elseif ($found.Count) {
        Write-Output "$name running (PID $($found.ProcessId))"
    } else {
        Write-Output "$name stopped"
    }
}
