# Optional foreground supervisor. A normal shutdown always ends supervision.
$ErrorActionPreference = 'Stop'
$program = Join-Path $PSScriptRoot 'ReceiverHub.exe'
$delay = 5
while ($true) {
    $start = Get-Date
    $instance = Start-Process -FilePath $program -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -Wait -PassThru
    if ($instance.ExitCode -eq 0) { break }
    if (((Get-Date) - $start).TotalMinutes -gt 5) { $delay = 5 }
    Write-Warning "ReceiverHub exited with code $($instance.ExitCode). Restarting in $delay seconds."
    Start-Sleep -Seconds $delay
    $delay = [Math]::Min(120, $delay * 2)
}
