[CmdletBinding()]
param(
    [Parameter(Mandatory)][string] $Cache,
    [Parameter(Mandatory)][string] $Output
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$cacheRoot = [IO.Path]::GetFullPath($Cache)
$runtimeRoot = [IO.Path]::GetFullPath($Output)
if (Test-Path -LiteralPath $runtimeRoot) { throw 'Use a fresh runtime output directory.' }
if ($runtimeRoot -match '[^\x20-\x7e]') { throw 'Use an ASCII-only build path for Windows Installer extraction.' }
New-Item -ItemType Directory -Path $cacheRoot -Force | Out-Null
New-Item -ItemType Directory -Path $runtimeRoot | Out-Null

function Get-VendorFile([string] $Name, [string] $Url, [string] $Sha256, [string] $Publisher = '') {
    $file = Join-Path $cacheRoot $Name
    if (!(Test-Path -LiteralPath $file)) {
        $partial = "$file.download"
        & curl.exe --fail --location --silent --show-error --retry 2 --output $partial $Url
        if ($LASTEXITCODE -ne 0) { throw "Could not download $Name." }
        if ((Get-FileHash -LiteralPath $partial).Hash -ne $Sha256) { throw "Unexpected hash for $Name." }
        Move-Item -LiteralPath $partial -Destination $file
    }
    if ((Get-FileHash -LiteralPath $file).Hash -ne $Sha256) { throw "Unexpected cached hash for $Name." }
    if ($Publisher) {
        $signature = Get-AuthenticodeSignature -LiteralPath $file
        if ($signature.Status -ne 'Valid' -or !$signature.SignerCertificate.Subject.Contains($Publisher)) {
            throw "Unverified vendor signature for $Name."
        }
    }
    return $file
}

$pythonInstaller = Get-VendorFile 'python-3.13.13-amd64.exe' 'https://www.python.org/ftp/python/3.13.13/python-3.13.13-amd64.exe' '3c9c81d80f91c002ced86d645422d81432c68c7d9b6b0e974768ca2e449a4d00' 'Python Software Foundation'
$postgresArchive = Get-VendorFile 'pg16.zip' 'https://get.enterprisedb.com/postgresql/postgresql-16.16-4-windows-x64-binaries.zip' '0e826c1a89861d42ebd2cbbb39a98a6ee500e5a4777851b28649351813a9dd96'
$wix = Get-VendorFile 'wix314.zip' 'https://github.com/wixtoolset/wix3/releases/download/wix3141rtm/wix314-binaries.zip' '6ac824e1642d6f7277d0ed7ea09411a508f6116ba6fae0aa5f2c7daa2ff43d31'
$inno = Get-VendorFile 'innosetup-6.7.4.exe' 'https://github.com/jrsoftware/issrc/releases/download/is-6_7_4/innosetup-6.7.4.exe' 'a549929319f9120716677c685535ca4671e4b937b5fdc87e2585f32d8eb30e8c' 'Pyrsys B.V.'
$language = Get-VendorFile 'ChineseSimplified-Inno-6.7.4.raw.isl' 'https://raw.githubusercontent.com/jrsoftware/issrc/c2913c993858a781fcb455bac8b8949c1c366cb8/Files/Languages/Unofficial/ChineseSimplified.isl' '7d544b9bb1d142cfa11f2e5d3cc8abe2e55f8e066c5124e3772675aa236e1278'

$wixRoot = Join-Path $runtimeRoot 'wix'
$installerParts = Join-Path $runtimeRoot 'python-parts'
$pythonRoot = Join-Path $runtimeRoot 'python'
$innoRoot = Join-Path $runtimeRoot 'inno'
Expand-Archive -LiteralPath $wix -DestinationPath $wixRoot
& (Join-Path $wixRoot 'dark.exe') -nologo -x $installerParts $pythonInstaller -o (Join-Path $runtimeRoot 'python-source.wxs')
if ($LASTEXITCODE -ne 0) { throw 'Could not extract the PSF installer components.' }
New-Item -ItemType Directory -Path $pythonRoot | Out-Null
foreach ($name in @('core','exe','lib','tcltk')) {
    $msi = Join-Path $installerParts "AttachedContainer/$name.msi"
    $signature = Get-AuthenticodeSignature -LiteralPath $msi
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Python Software Foundation') {
        throw "Unverified Python component $name."
    }
    $msiLog = Join-Path $runtimeRoot "msi-$name.log"
    $arguments = '/a "{0}" TARGETDIR="{1}" /qn /norestart /L*v "{2}"' -f $msi, $pythonRoot, $msiLog
    $process = Start-Process -FilePath msiexec.exe -ArgumentList $arguments -WindowStyle Hidden -PassThru -Wait
    if ($process.ExitCode -ne 0) { throw "Could not unpack $name (MSI code $($process.ExitCode))." }
}
$python = Join-Path $pythonRoot 'python.exe'
& $python -I -m ensurepip --default-pip
if ($LASTEXITCODE -ne 0) { throw 'Could not bootstrap pip from the bundled stdlib.' }
$lock = Join-Path $runtimeRoot 'harness-windows.lock.txt'
Push-Location $repo
try {
    & uv export --frozen --extra harness --extra harness-windows --extra feishu --no-dev --no-emit-project --format requirements-txt --no-header --output-file $lock | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Could not export the immutable Harness dependency lock.' }
} finally { Pop-Location }
$wheels = Join-Path $cacheRoot 'wheelhouse'
& $python -I -m pip --isolated --disable-pip-version-check download --index-url https://pypi.org/simple --only-binary ':all:' --require-hashes -r $lock --dest $wheels
if ($LASTEXITCODE -ne 0) { throw 'Could not prepare the pinned Windows wheels.' }
& $python -I -m pip --isolated --disable-pip-version-check install --no-index --no-compile --require-hashes --find-links $wheels -r $lock
if ($LASTEXITCODE -ne 0) { throw 'Could not assemble the standalone Python runtime.' }
& $python -I -B -c "from importlib.metadata import version; from lark_oapi.ws import Client; assert version('lark-oapi') == '1.5.3'"
if ($LASTEXITCODE -ne 0) { throw 'The locked Feishu long-connection SDK failed its standalone import.' }

& tar.exe -xf $postgresArchive -C $runtimeRoot pgsql/bin pgsql/lib pgsql/share pgsql/server_license.txt pgsql/commandlinetools_3rd_party_licenses.txt
if ($LASTEXITCODE -ne 0) { throw 'Could not extract the verified PostgreSQL runtime.' }
$innoLog = Join-Path $runtimeRoot 'inno-install.log'
$arguments = '/PORTABLE=1 /VERYSILENT /CURRENTUSER /NORESTART /DIR="{0}" /LOG="{1}"' -f $innoRoot, $innoLog
$process = Start-Process -FilePath $inno -ArgumentList $arguments -WindowStyle Hidden -PassThru -Wait
if ($process.ExitCode -ne 0) { throw 'Could not unpack the portable Inno compiler.' }
$messages = [IO.File]::ReadAllText($language, [Text.UTF8Encoding]::new($false, $true))
[IO.File]::WriteAllText((Join-Path $innoRoot 'Languages/ChineseSimplified.isl'), $messages, [Text.UTF8Encoding]::new($true))
[pscustomobject]@{
    PythonRuntime = $pythonRoot
    PostgresRuntime = Join-Path $runtimeRoot 'pgsql'
    InnoCompiler = Join-Path $innoRoot 'ISCC.exe'
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $runtimeRoot 'runtimes.json') -Encoding utf8
