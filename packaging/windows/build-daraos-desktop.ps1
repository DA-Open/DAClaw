[CmdletBinding()]
param(
    [Parameter(Mandatory)][string] $Revision,
    [Parameter(Mandatory)][ValidatePattern('^\d+\.\d+\.\d+$')][string] $Version,
    [Parameter(Mandatory)][string] $PythonRuntime,
    [Parameter(Mandatory)][string] $PostgresRuntime,
    [Parameter(Mandatory)][string] $VcRuntime,
    [Parameter(Mandatory)][string] $InnoCompiler,
    [Parameter(Mandatory)][string] $Output,
    [string] $WebArtifact,
    [string] $UpdateConfigFile,
    [switch] $Offline
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$sha = (git -C $repo rev-parse --verify "$Revision^{commit}").Trim()
if ($LASTEXITCODE -ne 0 -or $sha -notmatch '^[a-f0-9]{40}$') {
    throw 'Provide an exact Git revision for the desktop bundle.'
}
$outputRoot = [IO.Path]::GetFullPath($Output)
if (Test-Path -LiteralPath $outputRoot) { throw 'Choose a fresh output directory.' }
$pythonRoot = (Resolve-Path -LiteralPath $PythonRuntime).Path
$postgresRoot = (Resolve-Path -LiteralPath $PostgresRuntime).Path
$crtRoot = (Resolve-Path -LiteralPath $VcRuntime).Path
$compiler = (Resolve-Path -LiteralPath $InnoCompiler).Path
$artifactTool = Join-Path $repo 'packaging/release/release-assets.cjs'
$npmOptions = @('--prefer-offline', '--no-audit', '--no-fund')
if ($Offline) { $npmOptions += '--offline' }
$updateConfig = @()
if ($UpdateConfigFile) { $updateConfig += (Resolve-Path -LiteralPath $UpdateConfigFile).Path }
$snapshot = Join-Path $outputRoot 'source'
$payload = Join-Path $outputRoot 'payload'
$application = Join-Path $payload 'app'
New-Item -ItemType Directory -Path $snapshot,$payload,$application | Out-Null

function Copy-Runtime([string] $Source, [string] $Target, [string[]] $Exclusions) {
    & robocopy.exe $Source $Target /E /XJ /R:1 /W:1 /NFL /NDL /NJH /NJS /NP @Exclusions
    if ($LASTEXITCODE -ge 8) { throw "Could not stage the runtime from $Source." }
}

$archive = Join-Path $outputRoot 'source.tar'
git -C $repo archive --format=tar -o $archive $sha
if ($LASTEXITCODE -ne 0) { throw 'Git archive failed.' }
tar.exe -xf $archive -C $snapshot
if ($LASTEXITCODE -ne 0) { throw 'Source extraction failed.' }

# This Python workbench needs only the production Harness source and its
# existing parser and presentation modules. No checkout or config is shipped.
foreach ($relative in @('src/harness', 'agent/data_agent', 'agent/__init__.py',
    'environments/benchmarks/harness_product', 'packaging/release/candidate-version.txt',
    'tools/patch_parser.py', 'tools/__init__.py', 'daclaw_constants.py', 'LICENSE')) {
    $destination = Join-Path $application $relative
    New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $snapshot $relative) -Destination $destination -Recurse
}
Set-Content -LiteralPath (Join-Path $application 'benchmark-revision.txt') -Value $sha -Encoding ascii
$scriptOutput = Join-Path $application 'scripts/harness'
New-Item -ItemType Directory -Path $scriptOutput | Out-Null
Get-ChildItem -LiteralPath (Join-Path $snapshot 'scripts/harness') -File | Where-Object {
    $_.Name -match '^(desktop_.*|local_.*|personal_device_bridge|remote_folder_bridge|evaluation_downloads)\.py$' -or
        $_.Name -eq 'evaluation_downloads_sources.json'
} | Copy-Item -Destination $scriptOutput
foreach ($name in @('desktop_local_runtime.py', 'remote_folder_bridge.py', 'desktop_evaluations.py',
    'desktop_evaluation_data.py', 'evaluation_downloads.py', 'evaluation_downloads_sources.json')) {
    if (!(Test-Path -LiteralPath (Join-Path $scriptOutput $name))) { throw "Source revision lacks $name." }
}

$privatePython = Join-Path $payload 'runtime/python'
$privatePostgres = Join-Path $payload 'runtime/postgresql'
Copy-Runtime $pythonRoot $privatePython @('/XD','Scripts','__pycache__','test','tests','ensurepip','idlelib','demos',
    '/XF','*.pyc','*.pdb','*.msi','pyvenv.cfg')
Copy-Runtime $postgresRoot $privatePostgres @('/XD','pgAdmin 4','StackBuilder','symbols','doc','include',
    '/XF','*.pdb','*.msi','*.key','pgpass.conf')
$crtManifest = foreach ($name in @('vcruntime140.dll','vcruntime140_1.dll','msvcp140.dll')) {
    $runtimeFile = Get-Item -LiteralPath (Join-Path $crtRoot $name)
    $signature = Get-AuthenticodeSignature -LiteralPath $runtimeFile.FullName
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Microsoft Corporation') {
        throw "Unverified Microsoft app-local runtime DLL: $name."
    }
    foreach ($destination in @($privatePython, (Join-Path $privatePostgres 'bin'))) {
        Copy-Item -LiteralPath $runtimeFile.FullName -Destination (Join-Path $destination $name) -Force
    }
    [pscustomobject]@{ file = $name; version = $runtimeFile.VersionInfo.FileVersion
        sha256 = (Get-FileHash -LiteralPath $runtimeFile.FullName).Hash.ToLowerInvariant() }
}
$crtManifest | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $outputRoot 'microsoft-runtime.json') -Encoding utf8
foreach ($relative in @('runtime/python/python.exe','runtime/python/python313.dll',
    'runtime/postgresql/bin/postgres.exe','runtime/postgresql/bin/pg_ctl.exe',
    'runtime/postgresql/bin/initdb.exe','runtime/postgresql/share/postgres.bki')) {
    if (!(Test-Path -LiteralPath (Join-Path $payload $relative))) { throw "Missing runtime component $relative." }
}
$py = Join-Path $privatePython 'python.exe'
$runtimeCheck = @'
import json
import sys, site
from datetime import datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo, reset_tzpath

import tkinter, asyncpg, duckdb, pyarrow, cryptography, pandas, tzdata, scipy
from lxml import etree
from openpyxl import Workbook

assert not site.ENABLE_USER_SITE
assert (duckdb.__version__, pyarrow.__version__) == ('1.5.6', '23.0.1')
reset_tzpath(())
assert datetime(2026, 1, 1, tzinfo=ZoneInfo('UTC')).utcoffset() == timedelta(0)
assert datetime(2026, 1, 1, tzinfo=ZoneInfo('Asia/Shanghai')).utcoffset() == timedelta(hours=8)
book = Workbook()
book.active.append(['amount'])
book.active.append([67])
with BytesIO() as stream:
    book.save(stream)
    stream.seek(0)
    assert pandas.read_excel(stream, engine='openpyxl')['amount'].tolist() == [67]

sys.path[:0] = [sys.argv[1], str(Path(sys.argv[1]) / 'src')]
import harness.api.app
from harness import feishu_socket
import scripts.harness.remote_folder_bridge

# Validate the trimmed runtime, including the SDK's protobuf and event
# dispatcher, before packaging the shell. This performs no network calls.
for package, expected in (('lark-oapi', feishu_socket.SDK_VERSION), ('websockets', '15.0.1')):
    try:
        installed = version(package)
    except PackageNotFoundError:
        raise SystemExit(
            f'Bundled Python is missing {package}=={expected}. Rebuild the Windows Python runtime from uv.lock.'
        ) from None
    if installed != expected:
        raise SystemExit(
            f'Bundled Python requires {package}=={expected}, found {installed}. Rebuild the Windows Python runtime from uv.lock.'
        )

from lark_oapi.ws.pb.pbbp2_pb2 import Frame

app_id = 'cli_runtime_fixture'
events = []
client = feishu_socket._sdk_client(
    app_id, 'isolated-runtime-probe', lambda event: events.append(feishu_socket._sdk_message(event, app_id)),
)
payload = json.dumps({
    'schema': '2.0',
    'header': {'event_id': 'ev_runtime', 'app_id': app_id, 'event_type': 'im.message.receive_v1', 'token': ''},
    'event': {
        'sender': {'sender_type': 'user', 'sender_id': {'open_id': 'ou_runtime'}},
        'message': {'message_id': 'om_runtime', 'chat_id': 'oc_runtime', 'chat_type': 'p2p',
                    'message_type': 'text', 'content': '{"text":"runtime smoke"}', 'create_time': '1797200000123'},
    },
}).encode()
decoded = Frame.FromString(Frame(SeqID=1, LogID=1, service=1, method=1, payload=payload).SerializeToString())
client._event_handler.do_without_validation(decoded.payload)
assert len(events) == 1 and events[0] is not None and events[0].text == 'runtime smoke'
assert events[0].sender_open_id == 'ou_runtime' and events[0].chat_type == 'p2p'
print(sys.version.split()[0], tkinter.Tcl().eval('info patchlevel'), duckdb.__version__, pyarrow.__version__,
      pandas.__version__, tzdata.__version__)
print(f'Feishu SDK {version("lark-oapi")}, websockets {version("websockets")}: decoded a private text event offline')
'@
& $py -I -B -c $runtimeCheck $application
if ($LASTEXITCODE -ne 0) { throw 'Bundled Python runtime failed the isolated application import.' }
& (Join-Path $privatePostgres 'bin/postgres.exe') --version
if ($LASTEXITCODE -ne 0) { throw 'Bundled PostgreSQL failed its native smoke check.' }

$webDist = Join-Path $payload 'web-dist'
$webManifest = Join-Path $outputRoot 'web-assets.json'
if ($WebArtifact) {
    $webRoot = (Resolve-Path -LiteralPath $WebArtifact).Path
    & node $artifactTool stage $snapshot $Version $sha (Join-Path $webRoot 'web-dist') (Join-Path $webRoot 'web-assets.json') $webDist $webManifest
    if ($LASTEXITCODE -ne 0) { throw 'The shared Web artifact did not match this desktop build.' }
} else {
    Push-Location (Join-Path $snapshot 'web')
    try {
        & npm.cmd ci @npmOptions
        if ($LASTEXITCODE -ne 0) { throw 'npm ci failed for Web.' }
        & npm.cmd run build -- --outDir $webDist
        if ($LASTEXITCODE -ne 0) { throw 'Could not build Web.' }
    } finally { Pop-Location }
    & node $artifactTool create $snapshot $Version $sha $webDist $webManifest
    if ($LASTEXITCODE -ne 0) { throw 'Could not record the built Web assets.' }
}

Push-Location (Join-Path $snapshot 'desktop')
try {
    & npm.cmd ci @npmOptions
    if ($LASTEXITCODE -ne 0) { throw 'npm ci failed for desktop.' }
    & npm.cmd run pack:win -- (Join-Path $payload 'shell') $Version @updateConfig
    if ($LASTEXITCODE -ne 0) { throw 'Could not build desktop.' }
} finally { Pop-Location }
$shellApp = Join-Path $payload 'shell/resources/app'
if ($UpdateConfigFile -and !(Test-Path -LiteralPath (Join-Path $shellApp 'update-config.json'))) {
    throw 'The fixed source does not package a trusted update configuration.'
}
& node $artifactTool desktop $snapshot $Version $sha (Join-Path $shellApp 'dara-build.json')
if ($LASTEXITCODE -ne 0) { throw 'Could not record the installed desktop identity.' }

Copy-Item -LiteralPath (Join-Path $snapshot 'web/public/favicon.ico') -Destination (Join-Path $payload 'DaraOS.ico')
@("commit=$sha", "version=$Version", 'architecture=windows-x64') |
    Set-Content -LiteralPath (Join-Path $payload 'version.txt') -Encoding utf8

$sensitive = Get-ChildItem -LiteralPath $payload -Recurse -File | Where-Object {
    $_.Name -match '^(\.env(?:\..*)?|pgpass\.conf|id_rsa|id_ed25519)$|\.(?:sqlite3|duckdb|pgdata|pfx|key)$'
}
if ($sensitive) { throw 'Unexpected configuration, private file, or database in the installer payload.' }

$manifest = Get-ChildItem -LiteralPath $payload -Recurse -File | Sort-Object FullName | ForEach-Object {
    $path = $_.FullName
    $relative = [IO.Path]::GetRelativePath($payload, $path).Replace('\', '/')
    '{0}  {1}' -f (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant(), $relative
}
$manifest | Set-Content -LiteralPath (Join-Path $outputRoot 'payload.sha256') -Encoding utf8
$definition = Join-Path $snapshot 'packaging/windows/DaraOSDesktop.iss'
& $compiler "/DPayload=$payload" "/DDestination=$outputRoot" "/DProductVersion=$Version" "/DShortCommit=$($sha.Substring(0, 8))" $definition
if ($LASTEXITCODE -ne 0) { throw 'Inno Setup could not build DaraOS-Setup.exe.' }
$setup = Join-Path $outputRoot 'DaraOS-Setup.exe'
$webIdentity = Get-Content -LiteralPath $webManifest -Raw | ConvertFrom-Json
@{
    commit = $sha
    version = $Version
    sha256 = (Get-FileHash -LiteralPath $setup -Algorithm SHA256).Hash.ToLowerInvariant()
    bytes = (Get-Item -LiteralPath $setup).Length
    files = $manifest.Count
    signature = (Get-AuthenticodeSignature -LiteralPath $setup).Status.ToString()
    api_compat = $webIdentity.api_compat
    pg_schema = $webIdentity.pg_schema
    web_assets_sha256 = $webIdentity.assets_sha256
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $outputRoot 'installer.json') -Encoding utf8
