param(
  [int]$ServerPid,
  [int]$LauncherPid,
  [int]$CompanionPid,
  [string]$Uninstaller,
  [string]$InstallDir,
  [string]$CompanionPidFile,
  [string]$SupervisorFile
)

$ErrorActionPreference = 'Stop'
$tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$scriptPath = [IO.Path]::GetFullPath($SupervisorFile)
$installRoot = [IO.Path]::GetFullPath($InstallDir)
$uninstallerPath = [IO.Path]::GetFullPath($Uninstaller)
$companionPidFilePath = [IO.Path]::GetFullPath($CompanionPidFile)
if (-not $tempRoot.EndsWith([IO.Path]::DirectorySeparatorChar)) { $tempRoot += [IO.Path]::DirectorySeparatorChar }
if (-not $scriptPath.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase) -or
    [IO.Path]::GetFileName($scriptPath) -notlike 'etu-ai-uninstall-*.ps1' -or
    -not $uninstallerPath.StartsWith($installRoot.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase) -or
    [IO.Path]::GetFileName($uninstallerPath) -ne 'unins000.exe' -or
    -not $companionPidFilePath.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase) -or
    [IO.Path]::GetFileName($companionPidFilePath) -notlike 'etu-ai-companion-*.pid' -or
    -not (Test-Path -LiteralPath $uninstallerPath -PathType Leaf)) {
  exit 2
}

try {
  $deadline = [DateTime]::UtcNow.AddSeconds(90)
  do {
    $alive = $false
    foreach ($processId in @($ServerPid, $LauncherPid)) {
      if ($processId -gt 0 -and (Get-Process -Id $processId -ErrorAction SilentlyContinue)) { $alive = $true }
    }
    if (-not $alive) { break }
    Start-Sleep -Milliseconds 250
  } while ([DateTime]::UtcNow -lt $deadline)
  if ($alive) { throw 'ETU-AI did not shut down before the uninstaller timeout.' }

  if ($CompanionPid -gt 0) {
    $candidate = Get-Process -Id $CompanionPid -ErrorAction SilentlyContinue
    $expectedPython = [IO.Path]::GetFullPath((Join-Path $installRoot 'python\python.exe'))
    if ($candidate -and $candidate.Path -and
        [string]::Equals([IO.Path]::GetFullPath([string]$candidate.Path), $expectedPython, [StringComparison]::OrdinalIgnoreCase)) {
      Stop-Process -Id $CompanionPid -Force -ErrorAction SilentlyContinue
      $companionDeadline = [DateTime]::UtcNow.AddSeconds(10)
      while ((Get-Process -Id $CompanionPid -ErrorAction SilentlyContinue) -and [DateTime]::UtcNow -lt $companionDeadline) {
        Start-Sleep -Milliseconds 200
      }
      if (Get-Process -Id $CompanionPid -ErrorAction SilentlyContinue) { throw 'The ETU-AI companion did not close before uninstall.' }
    }
  }

  Remove-Item -LiteralPath $companionPidFilePath -Force -ErrorAction SilentlyContinue
  Start-Process -FilePath $uninstallerPath -WorkingDirectory $tempRoot -WindowStyle Normal
} catch {
  try {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show(
      "La désinstallation d’ETU-AI n’a pas pu démarrer : $($_.Exception.Message)",
      'ETU-AI', [Windows.Forms.MessageBoxButtons]::OK, [Windows.Forms.MessageBoxIcon]::Error
    ) | Out-Null
  } catch { }
  throw
} finally {
  Remove-Item -LiteralPath $scriptPath -Force -ErrorAction SilentlyContinue
}
