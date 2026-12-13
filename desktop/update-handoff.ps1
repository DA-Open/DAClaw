$ErrorActionPreference = 'Stop'

function Same-Path($left, $right) {
    [StringComparer]::OrdinalIgnoreCase.Equals([IO.Path]::GetFullPath($left), [IO.Path]::GetFullPath($right))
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
        [Console]::WriteLine('ARMED')
        Wait-ApplicationReleased $oldApp $appPath $expires
        $stream.Position = 0
        if (([BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()) -cne $digest -or
            $expires -le [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()) {
            throw 'verify'
        }
        $installer = Start-Process -FilePath $file -WorkingDirectory $directory -PassThru
    } finally {
        $stream.Dispose()
        $sha.Dispose()
        $oldApp.Dispose()
    }
    $installer.WaitForExit()
    # On a known installer exit, including Cancel, remove only this validated
    # package and its now-empty stage. A failure before launch leaves it for a
    # verified retry. Any unexpected files in the directory are left untouched.
    Assert-PrivateStage $directory
    if ([IO.File]::GetAttributes($file) -band [IO.FileAttributes]::ReparsePoint) { throw 'file' }
    [IO.File]::Delete($file)
    [IO.Directory]::Delete($directory)
} catch {
    exit 1
}
