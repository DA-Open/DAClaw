[CmdletBinding()]
param(
    [Parameter(Mandatory)][string] $Revision,
    [Parameter(Mandatory)][ValidatePattern('^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$')][string] $Version,
    [Parameter(Mandatory)][string] $Output,
    [string] $PythonRuntime,
    [string] $PostgresRuntime,
    [string] $VcRuntime,
    [string] $InnoCompiler,
    [string] $UpdateConfigFile,
    [string] $WebPublishDirectory,
    [string] $WebServingDirectory,
    [switch] $WebOnly,
    [switch] $Offline
)

$ErrorActionPreference = 'Stop'
if (!$WebOnly -and (!$IsWindows -or !$PythonRuntime -or !$PostgresRuntime -or !$VcRuntime -or !$InnoCompiler)) {
    throw 'Supply the Windows Python, PostgreSQL, VC runtime and Inno compiler, or choose -WebOnly.'
}
if ($WebOnly -and $UpdateConfigFile) { throw 'A desktop update configuration requires a Windows build.' }
if ($WebServingDirectory -and !$WebPublishDirectory) { throw 'A serving directory requires an explicit Web publication directory.' }
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$sha = (git -C $repo rev-parse --verify --end-of-options "$Revision^{commit}").Trim()
if ($LASTEXITCODE -ne 0 -or $sha -notmatch '^[a-f0-9]{40}$') { throw 'Supply a Git commit for the release.' }
$outputRoot = [IO.Path]::GetFullPath($Output)
if (Test-Path -LiteralPath $outputRoot) { throw 'Choose a fresh release directory.' }
$work = Join-Path $outputRoot 'build-work'
$source = Join-Path $work 'source'
$webDist = Join-Path $outputRoot 'web-dist'
$webManifest = Join-Path $outputRoot 'web-assets.json'
$webProxy = Join-Path $outputRoot 'nginx-personal.conf'
$webZip = Join-Path $outputRoot 'DaraOS-Web.zip'
$sourceTar = Join-Path $work 'source.tar'
$assetTool = Join-Path $PSScriptRoot 'release-assets.cjs'
$npmOptions = @('--prefer-offline', '--no-audit', '--no-fund')
if ($Offline) { $npmOptions += '--offline' }
$npm = if ($IsWindows) { 'npm.cmd' } else { 'npm' }

New-Item -ItemType Directory -Path $outputRoot,$work,$source | Out-Null
$archivePaths = @('web','src/harness/storage/migrations/versions','docker/harness/nginx.conf',
    'src/harness/api', 'scripts/harness', 'packaging/release/api-surfaces.txt')
if (git -C $repo ls-tree --name-only $sha -- packaging/release/github-update.json) {
    $archivePaths += 'packaging/release/github-update.json'
}
git -C $repo archive --format=tar -o $sourceTar $sha -- @archivePaths
if ($LASTEXITCODE -ne 0) { throw 'Could not archive the fixed Web source.' }
& tar -xf $sourceTar -C $source
if ($LASTEXITCODE -ne 0) { throw 'Could not extract the fixed Web source.' }

& python -I (Join-Path $PSScriptRoot 'check_surfaces.py') $source
if ($LASTEXITCODE -ne 0) { throw 'Resolve the API surface inventory before packaging.' }

Push-Location (Join-Path $source 'web')
$previousVersion = $env:VITE_DARA_RELEASE_VERSION
$previousCommit = $env:VITE_DARA_RELEASE_COMMIT
try {
    & $npm ci @npmOptions
    if ($LASTEXITCODE -ne 0) { throw 'npm ci failed for Web.' }
    $env:VITE_DARA_RELEASE_VERSION = $Version
    $env:VITE_DARA_RELEASE_COMMIT = $sha
    & $npm run build -- --outDir $webDist
    if ($LASTEXITCODE -ne 0) { throw 'Could not build the personal Web app.' }
} finally {
    $env:VITE_DARA_RELEASE_VERSION = $previousVersion
    $env:VITE_DARA_RELEASE_COMMIT = $previousCommit
    Pop-Location
}
& node $assetTool create $source $Version $sha $webDist $webManifest
if ($LASTEXITCODE -ne 0) { throw 'Could not record Web artifact integrity.' }
& node $assetTool web-proxy $source $Version $sha $webProxy
if ($LASTEXITCODE -ne 0) { throw 'Could not stage the independent Web proxy.' }

$webReadme = Join-Path $PSScriptRoot 'Web-deploy.md'
$assets = Get-Content -LiteralPath $webManifest -Raw | ConvertFrom-Json
$archive = [IO.Compression.ZipFile]::Open($webZip, [IO.Compression.ZipArchiveMode]::Create)
try {
    $entries = [ordered]@{
        'README.md' = $webReadme
        'nginx-personal.conf' = $webProxy
        'web-assets.json' = $webManifest
    }
    foreach ($file in $assets.files) { $entries.Add("web-dist/$($file.path)", (Join-Path $webDist $file.path)) }
    foreach ($entry in $entries.GetEnumerator()) {
        $target = $archive.CreateEntry($entry.Key, [IO.Compression.CompressionLevel]::Optimal)
        $target.LastWriteTime = [DateTimeOffset]::new(2000, 1, 1, 0, 0, 0, [TimeSpan]::Zero)
        $inputStream = [IO.File]::OpenRead($entry.Value)
        try {
            $stream = $target.Open()
            try { $inputStream.CopyTo($stream) } finally { $stream.Dispose() }
        } finally { $inputStream.Dispose() }
    }
} finally { $archive.Dispose() }

function ArtifactInfo([string] $File) {
    return [ordered]@{
        file = (Split-Path -Leaf $File)
        bytes = (Get-Item -LiteralPath $File).Length
        sha256 = (Get-FileHash -LiteralPath $File -Algorithm SHA256).Hash.ToLowerInvariant()
    }
}

$result = [ordered]@{
    manifest_version = 1
    version = $assets.version
    commit = $assets.commit
    api_compat = $assets.api_compat
    pg_schema = $assets.pg_schema
    web_assets_sha256 = $assets.assets_sha256
    node = (& node --version).Trim()
    npm = (& $npm --version).Trim()
    web = (ArtifactInfo $webZip)
}
if (!$WebOnly) {
    $windows = Join-Path $work 'windows'
    $arguments = @{
        Revision = $sha; Version = $Version; Output = $windows; WebArtifact = $outputRoot
        PythonRuntime = $PythonRuntime; PostgresRuntime = $PostgresRuntime
        VcRuntime = $VcRuntime; InnoCompiler = $InnoCompiler; Offline = $Offline
    }
    if (!$UpdateConfigFile -and ($archivePaths -contains 'packaging/release/github-update.json')) {
        $UpdateConfigFile = Join-Path $source 'packaging/release/github-update.json'
    }
    if ($UpdateConfigFile) { $arguments.UpdateConfigFile = $UpdateConfigFile }
    & (Join-Path $repo 'packaging/windows/build-daraos-desktop.ps1') @arguments
    $installer = Get-Content -LiteralPath (Join-Path $windows 'installer.json') -Raw | ConvertFrom-Json
    if ($installer.web_assets_sha256 -ne $assets.assets_sha256) { throw 'Windows did not stage the released Web assets.' }
    foreach ($name in @('DaraOS-Setup.exe', 'installer.json', 'payload.sha256')) {
        Copy-Item -LiteralPath (Join-Path $windows $name) -Destination $outputRoot
    }
    $result.windows = ArtifactInfo (Join-Path $outputRoot 'DaraOS-Setup.exe')
    $result.windows.authenticode = $installer.signature
    if ($UpdateConfigFile) {
        $embedded = Join-Path $windows 'payload/shell/resources/app/update-config.json'
        $result.windows.update_config_sha256 = (Get-FileHash -LiteralPath $embedded -Algorithm SHA256).Hash.ToLowerInvariant()
    }
}
$result | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $outputRoot 'release-artifacts.json') -Encoding utf8
if ($WebPublishDirectory) {
    $publishArguments = @($outputRoot, $WebPublishDirectory)
    if ($WebServingDirectory) { $publishArguments += $WebServingDirectory }
    & node (Join-Path $PSScriptRoot 'publish-web.cjs') publish @publishArguments
    if ($LASTEXITCODE -ne 0) { throw 'Artifacts built, but the Web publication directory was not updated.' }
} else {
    Write-Output 'Local release artifacts built. No deployment was performed.'
}
