$ErrorActionPreference = 'Stop'

function Same-Path($left, $right) {
    [StringComparer]::OrdinalIgnoreCase.Equals(
        [IO.Path]::GetFullPath($left).TrimEnd('\'), [IO.Path]::GetFullPath($right).TrimEnd('\'))
}

function Get-RegisteredApp([string]$root, [string]$version) {
    if ($version -notmatch '^\d{1,8}\.\d{1,8}\.\d{1,8}$') { throw 'version' }
    $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{3C9E19F3-2FFA-42EC-8BBC-04EE4A78A795}_is1'
    $entry = Get-ItemProperty -LiteralPath $key
    $registeredRoot = $entry.'Inno Setup: App Path'
    if (!$registeredRoot -or !(Same-Path $root $registeredRoot) -or
        $entry.DisplayVersion -cne $version -or !$entry.DisplayIcon) { throw 'registration' }
    $icon = ($entry.DisplayIcon -replace ',0$', '').Trim('"')
    $layout = [IO.Path]::GetDirectoryName($icon)
    $versions = [IO.Path]::Combine($root, 'versions')
    if ([IO.Path]::GetFileName($icon) -ine 'DaraOS.ico' -or
        !(Same-Path ([IO.Path]::GetDirectoryName($layout)) $versions) -or
        [IO.Path]::GetFileName($layout) -cnotmatch ('^' + [regex]::Escape($version) + '-[a-f0-9]{7,40}$')) {
        throw 'layout'
    }
    $shell = [IO.Path]::Combine($layout, 'shell')
    $app = [IO.Path]::Combine($shell, 'DaraOS.exe')
    foreach ($item in @($root, $versions, $layout, $shell, $app)) {
        if ([IO.File]::GetAttributes($item) -band [IO.FileAttributes]::ReparsePoint) { throw 'layout' }
    }
    return $app
}

function Quote-Argument([string]$argument) {
    # Windows argv syntax doubles the backslashes before a quote or the end.
    '"' + (($argument -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
}

function Restart-Arguments([string]$json) {
    # Windows PowerShell 5.1 emits the JSON array as one pipeline object.
    [string[]]$decoded = ConvertFrom-Json -InputObject $json
    return ($decoded | ForEach-Object { Quote-Argument $_ }) -join ' '
}

function Start-DaraApp([string]$app, [string]$arguments, [bool]$recovering) {
    $start = [Diagnostics.ProcessStartInfo]::new($app)
    $start.Arguments = $arguments
    $start.WorkingDirectory = [IO.Directory]::GetParent($app).Parent.FullName
    # Launch through the shell so the new GUI process cannot inherit the
    # relay's dead standard streams. Only this exiting worker's env changes.
    $start.UseShellExecute = $true
    foreach ($entry in @(Get-ChildItem Env:DARA_UPDATE_*)) {
        [Environment]::SetEnvironmentVariable($entry.Name, $null, 'Process')
    }
    if ($recovering) { $env:DARA_UPDATE_FAILED = '1' }
    $appProcess = [Diagnostics.Process]::Start($start)
    $appProcess.Dispose()
}

function Assert-PrivateStage($directory) {
    if ([IO.Path]::GetFileName($directory) -notmatch '^dara-update-[0-9a-f-]{36}$' -or
        ([IO.File]::GetAttributes($directory) -band [IO.FileAttributes]::ReparsePoint)) { throw 'stage' }
    $acl = [IO.Directory]::GetAccessControl($directory)
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    if (!$acl.AreAccessRulesProtected -or $rules.Count -ne 2 -or
        $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $script:owner.Value) { throw 'owner' }
    $allowed = @($script:owner.Value, 'S-1-5-18')
    foreach ($rule in $rules) {
        if ($rule.IdentityReference.Value -notin $allowed -or $rule.IsInherited -or
            $rule.AccessControlType -ne 'Allow' -or $rule.FileSystemRights -ne 'FullControl') { throw 'acl' }
        $allowed = @($allowed | Where-Object { $_ -ne $rule.IdentityReference.Value })
    }
    if ($allowed.Count -ne 0) { throw 'acl' }
}

function Test-ApplicationReleased($appPath) {
    $name = [IO.Path]::GetFileNameWithoutExtension($appPath)
    $processes = [Diagnostics.Process]::GetProcessesByName($name)
    try {
        foreach ($process in $processes) {
            try {
                if (!$process.HasExited -and (Same-Path $process.MainModule.FileName $appPath)) { return $false }
            } catch {
                # A same-name process may be exiting. An unidentifiable live
                # image is not evidence that the executable can be replaced.
                return $false
            }
        }
        try {
            # Check sharing without changing the installed executable.
            $image = [IO.File]::Open($appPath, 'Open', 'Read', 'None')
            $image.Dispose()
            return $true
        } catch [IO.IOException] {
            return $false
        }
    } finally {
        foreach ($process in $processes) { $process.Dispose() }
    }
}

function Wait-ApplicationReleased($oldApp, $appPath, $expires) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while ($clock.ElapsedMilliseconds -lt 90000 -and $expires -gt [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()) {
        if (!$oldApp.WaitForExit(100)) { continue }
        if (Test-ApplicationReleased $appPath) { return }
        Start-Sleep -Milliseconds 100
    }
    throw 'process'
}

function Invoke-HandoffRelay {
    $start = [Diagnostics.ProcessStartInfo]::new([IO.Path]::Combine($PSHOME, 'powershell.exe'))
    $start.Arguments = '-NoLogo -NoProfile -NonInteractive -EncodedCommand ' + $env:DARA_UPDATE_HELPER_CODE
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.EnvironmentVariables.Remove('DARA_UPDATE_HELPER_CODE')
    $start.EnvironmentVariables['DARA_UPDATE_OPERATION'] = 'handoff'
    $worker = [Diagnostics.Process]::Start($start)
    try {
        if ($worker.StandardOutput.ReadLine() -cne 'READY') { throw 'worker' }
        [Console]::WriteLine('READY')
        if ([Console]::ReadLine() -cne 'GO') { throw 'approval' }
        $worker.StandardInput.WriteLine('GO')
        $worker.StandardInput.Close()
        if ($worker.StandardOutput.ReadLine() -cne 'ARMED') { throw 'worker' }
        [Console]::WriteLine('ARMED')
        $worker.WaitForExit()
    } finally {
        # EOF cancels an unapproved worker, including when Windows kills this
        # relay. After ARMED the worker uses no additional pipe messages.
        $worker.StandardInput.Close()
        $worker.Dispose()
    }
}

$approved = $false
$restart = $false
try {
    if ($env:DARA_UPDATE_OPERATION -eq 'relay') {
        Invoke-HandoffRelay
        exit 0
    }
    $script:owner = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $directory = $env:DARA_UPDATE_STAGE
    if ($env:DARA_UPDATE_OPERATION -eq 'stage') {
        if ([IO.Directory]::Exists($directory) -or [IO.File]::Exists($directory)) { throw 'exists' }
        $permissions = [Security.AccessControl.DirectorySecurity]::new()
        $permissions.SetOwner($script:owner)
        $permissions.SetAccessRuleProtection($true, $false)
        $system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
        $inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
        foreach ($sid in @($script:owner, $system)) {
            $permissions.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
                $sid, 'FullControl', $inherit, 'None', 'Allow'))
        }
        [void][IO.Directory]::CreateDirectory($directory, $permissions)
        Assert-PrivateStage $directory
        [Console]::WriteLine('READY')
        exit 0
    }
    if ($env:DARA_UPDATE_OPERATION -ne 'handoff') { throw 'operation' }
    $appPath = $env:DARA_UPDATE_APP
    $file = $env:DARA_UPDATE_FILE
    $size = [Int64]::Parse($env:DARA_UPDATE_BYTES)
    $expires = [Int64]::Parse($env:DARA_UPDATE_EXPIRES)
    $digest = $env:DARA_UPDATE_SHA256
    if (!(Same-Path ([IO.Path]::GetDirectoryName($file)) $directory) -or
        [IO.Path]::GetFileName($file) -notmatch '^DaraOS-Setup(?:-[A-Za-z0-9][A-Za-z0-9.-]{0,80})?\.exe$' -or
        $digest -cnotmatch '^[a-f0-9]{64}$') { throw 'file' }
    Assert-PrivateStage $directory
    if ([IO.File]::GetAttributes($file) -band [IO.FileAttributes]::ReparsePoint) { throw 'file' }
    $oldApp = [Diagnostics.Process]::GetProcessById([Int32]::Parse($env:DARA_UPDATE_PID))
    $null = $oldApp.Handle  # Hold the specific live image, even if its PID is later reused.
    if ($oldApp.HasExited -or !(Same-Path $oldApp.MainModule.FileName $appPath)) { throw 'process' }
    $restart = ![string]::IsNullOrEmpty($env:DARA_UPDATE_VERSION)
    if ($restart) {
        $root = [IO.Directory]::GetParent($appPath).Parent.Parent.Parent.FullName
        $currentVersion = $env:DARA_UPDATE_CURRENT
        $version = $env:DARA_UPDATE_VERSION
        $arguments = Restart-Arguments $env:DARA_UPDATE_RESTART_ARGS
        if ($version -notmatch '^\d{1,8}\.\d{1,8}\.\d{1,8}$' -or
            !(Same-Path (Get-RegisteredApp $root $currentVersion) $appPath)) { throw 'registration' }
    }

    # Hold a read-only Windows handle without write/delete sharing until the
    # verified executable is loaded. The installer may still open its image.
    $stream = [IO.File]::Open($file, 'Open', 'Read', 'Read')
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        if ($stream.Length -ne $size -or $expires -le [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() -or
            ([BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()) -cne $digest) {
            throw 'verify'
        }
        [Console]::WriteLine('READY')
        if ([Console]::ReadLine() -cne 'GO') { exit 1 }
        $approved = $true
        [Console]::WriteLine('ARMED')
        Wait-ApplicationReleased $oldApp $appPath $expires
        $stream.Position = 0
        if (([BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()) -cne $digest -or
            $expires -le [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()) {
            throw 'verify'
        }
        $flags = @('/SP-', '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/RESTARTEXITCODE=3010', '/NOCLOSEAPPLICATIONS')
        if ($restart) {
            if (!(Same-Path (Get-RegisteredApp $root $currentVersion) $appPath)) { throw 'registration' }
            $flags += '/DIR=' + (Quote-Argument $root)
        }
        $installer = Start-Process -FilePath $file -WorkingDirectory $directory -ArgumentList $flags -PassThru
    } finally {
        $stream.Dispose()
        $sha.Dispose()
        $oldApp.Dispose()
    }
    try {
        $installer.WaitForExit()
        $installerExit = $installer.ExitCode
    } finally {
        $installer.Dispose()
    }
    try {
        # Only reclaim this verified package and its now-empty stage.
        Assert-PrivateStage $directory
        if ([IO.File]::GetAttributes($file) -band [IO.FileAttributes]::ReparsePoint) { throw 'file' }
        [IO.File]::Delete($file)
        [IO.Directory]::Delete($directory)
    } catch {
        # A cleanup failure does not change the installer result.
    }
    if ($restart) {
        if ($installerExit -ne 0) { throw 'installer exit' }
        Start-DaraApp (Get-RegisteredApp $root $version) $arguments $false
    }
} catch {
    if ($approved -and $restart -and (Test-ApplicationReleased $appPath)) {
        try {
            Start-DaraApp $appPath $arguments $true
        } catch { }
    }
    exit 1
}
