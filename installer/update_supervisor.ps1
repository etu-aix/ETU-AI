param(
  [int]$ServerPid,
  [int]$LauncherPid,
  [int]$CompanionPid,
  [string]$Installer,
  [string]$AppLauncher,
  [string]$AppCompanion,
  [string]$CompanionPidFile,
  [string]$SupervisorFile,
  [string]$ExpectedSha256,
  [long]$ExpectedSize,
  [string]$Version
)

$ErrorActionPreference = 'Stop'
$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$installerPath = [IO.Path]::GetFullPath($Installer)
$companionPidFilePath = [IO.Path]::GetFullPath($CompanionPidFile)
if (-not $tempRoot.EndsWith([IO.Path]::DirectorySeparatorChar)) { $tempRoot += [IO.Path]::DirectorySeparatorChar }
if (-not $installerPath.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase) -or
    [IO.Path]::GetFileName($installerPath) -notlike 'etu-app-installer-*.exe' -or
    -not $companionPidFilePath.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase) -or
    $ExpectedSha256 -notmatch '^[0-9a-f]{64}$' -or $ExpectedSize -le 0) {
  exit 2
}
$installDir = [IO.Path]::GetFullPath([IO.Path]::GetDirectoryName($AppLauncher))
$statusFile = Join-Path $installDir 'storage\app-update-status.json'
$installerLog = Join-Path $installDir 'storage\app-update-installer.log'
function Write-UpdateStatus([string]$status, [string]$message) {
  $statusDir = Split-Path -Parent $statusFile
  [IO.Directory]::CreateDirectory($statusDir) | Out-Null
  $temporaryStatus = "$statusFile.tmp"
  @{ status = $status; version = $Version; message = $message } |
    ConvertTo-Json -Compress | Set-Content -LiteralPath $temporaryStatus -Encoding UTF8
  Move-Item -LiteralPath $temporaryStatus -Destination $statusFile -Force
}

$deadline = [DateTime]::UtcNow.AddSeconds(15)
do {
  $server = if ($ServerPid -gt 0) { Get-Process -Id $ServerPid -ErrorAction SilentlyContinue } else { $null }
  if (-not $server) { break }
  Start-Sleep -Milliseconds 250
} while ([DateTime]::UtcNow -lt $deadline)
$server = if ($ServerPid -gt 0) { Get-Process -Id $ServerPid -ErrorAction SilentlyContinue } else { $null }

try {
  if ($server) {
    # The API shutdown hook can leave Uvicorn or native worker threads alive.
    # After the graceful window, kill only the server PID if its executable is
    # confirmed to belong to this installation.
    $serverInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $ServerPid" -ErrorAction SilentlyContinue
    $installPrefix = $installDir.TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    if (-not $serverInfo.ExecutablePath -or -not $serverInfo.ExecutablePath.StartsWith($installPrefix, [StringComparison]::OrdinalIgnoreCase)) {
      throw 'ETU-AI server did not shut down and its executable path could not be verified.'
    }
    Stop-Process -Id $ServerPid -Force -ErrorAction SilentlyContinue
    $serverDeadline = [DateTime]::UtcNow.AddSeconds(10)
    while ((Get-Process -Id $ServerPid -ErrorAction SilentlyContinue) -and [DateTime]::UtcNow -lt $serverDeadline) {
      Start-Sleep -Milliseconds 200
    }
    if (Get-Process -Id $ServerPid -ErrorAction SilentlyContinue) { throw 'ETU-AI server process could not be stopped.' }
  }
  # run_launcher.py waits on the server child. Once that server has exited,
  # reap the launcher parent too so Inno Setup does not wait on its process.
  if ($LauncherPid -gt 0) {
    $launcher = Get-Process -Id $LauncherPid -ErrorAction SilentlyContinue
    if ($launcher -and $launcher.Path) {
      $expectedLauncher = [IO.Path]::GetFullPath($AppLauncher)
      $expectedPython = [IO.Path]::GetFullPath((Join-Path $installDir 'python\python.exe'))
      $actualLauncher = [IO.Path]::GetFullPath([string]$launcher.Path)
      if ([string]::Equals($actualLauncher, $expectedLauncher, [StringComparison]::OrdinalIgnoreCase) -or
          [string]::Equals($actualLauncher, $expectedPython, [StringComparison]::OrdinalIgnoreCase)) {
        Stop-Process -Id $LauncherPid -Force -ErrorAction SilentlyContinue
      }
    }
  }
  # The server may spawn Python workers that outlive its main PID. They hold
  # python.exe open and make Inno Setup abort with DeleteFile error 5. Only
  # stop processes whose executable is inside this exact installation tree.
  $installPrefix = $installDir.TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
  $ownedProcesses = Get-CimInstance Win32_Process | Where-Object {
    $_.ExecutablePath -and $_.ExecutablePath.StartsWith($installPrefix, [StringComparison]::OrdinalIgnoreCase)
  }
  foreach ($ownedProcess in $ownedProcesses) {
    Stop-Process -Id $ownedProcess.ProcessId -Force -ErrorAction SilentlyContinue
  }
  $processDeadline = [DateTime]::UtcNow.AddSeconds(10)
  do {
    $remainingOwned = Get-CimInstance Win32_Process | Where-Object {
      $_.ExecutablePath -and $_.ExecutablePath.StartsWith($installPrefix, [StringComparison]::OrdinalIgnoreCase)
    }
    if (-not $remainingOwned) { break }
    Start-Sleep -Milliseconds 250
  } while ([DateTime]::UtcNow -lt $processDeadline)
  if ($remainingOwned) { throw 'ETU-AI processes still hold files in the installation folder.' }
  if ($CompanionPid -gt 0) {
    $candidate = Get-Process -Id $CompanionPid -ErrorAction SilentlyContinue
    $expectedCompanion = [IO.Path]::GetFullPath($AppCompanion)
    $isCompanion = $false
    if ($candidate -and $candidate.Path) {
      $isCompanion = [string]::Equals([IO.Path]::GetFullPath([string]$candidate.Path), $expectedCompanion, [StringComparison]::OrdinalIgnoreCase)
    }
    if ($isCompanion) {
      Stop-Process -Id $CompanionPid -Force -ErrorAction SilentlyContinue
      $companionDeadline = [DateTime]::UtcNow.AddSeconds(10)
      while ((Get-Process -Id $CompanionPid -ErrorAction SilentlyContinue) -and [DateTime]::UtcNow -lt $companionDeadline) {
        Start-Sleep -Milliseconds 200
      }
      if (Get-Process -Id $CompanionPid -ErrorAction SilentlyContinue) { throw 'The ETU-AI companion did not close before the installer.' }
    }
  }
  $sha256 = [Security.Cryptography.SHA256]::Create()
  $packageStream = $null
  try {
    # Deny concurrent writes/deletes from the final hash check until setup exits.
    $packageStream = [IO.File]::Open($installerPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    if ($packageStream.Length -ne $ExpectedSize) { throw 'Installer size changed after authentication.' }
    $actualSha256 = [BitConverter]::ToString($sha256.ComputeHash($packageStream)).Replace('-', '').ToLowerInvariant()
    if ($actualSha256 -ne $ExpectedSha256) { throw 'Installer hash changed after authentication.' }
    Write-UpdateStatus 'installing' 'Mise à jour en cours…'
    $setupArguments = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', '/FORCECLOSEAPPLICATIONS',
      "/DIR=`"$installDir`"", "/LOG=`"$installerLog`"")
    $setup = Start-Process -FilePath $installerPath -ArgumentList $setupArguments -WindowStyle Hidden -PassThru -Wait
    if ($setup.ExitCode -ne 0) { throw "Installer exited with code $($setup.ExitCode). See $installerLog for details." }
    Write-UpdateStatus 'completed' 'Mise à jour terminée.'
  } finally {
    if ($packageStream) { $packageStream.Dispose() }
    $sha256.Dispose()
  }
} catch {
  Write-UpdateStatus 'error' "Échec de la mise à jour : $($_.Exception.Message)"
  throw
} finally {
  # Relaunch the existing installation after success, cancellation, or failure.
  Remove-Item -LiteralPath $companionPidFilePath -Force -ErrorAction SilentlyContinue
  try {
    $runtimePython = Join-Path $installDir 'python\python.exe'
    $launcherScript = Join-Path $installDir 'run_launcher.py'
    if ((Test-Path -LiteralPath $runtimePython) -and (Test-Path -LiteralPath $launcherScript)) {
      # Avoid PyInstaller's one-file extraction into a temporary _MEI directory
      # immediately after force-closing the previous launcher during an update.
      Start-Process -FilePath $runtimePython -ArgumentList @("`"$launcherScript`"", '--downloads') -WorkingDirectory $installDir -WindowStyle Hidden
    } elseif (Test-Path -LiteralPath $AppLauncher) {
      Start-Process -FilePath $AppLauncher -ArgumentList '--downloads' -WorkingDirectory $installDir -WindowStyle Hidden
    }
  } catch { }
  Remove-Item -LiteralPath $installerPath -Force -ErrorAction SilentlyContinue
  Remove-Item -LiteralPath $SupervisorFile -Force -ErrorAction SilentlyContinue
}
