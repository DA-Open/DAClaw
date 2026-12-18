# Requires PowerShell 7.3+, Node and (for -Publish only) GitHub CLI.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string] $Release,
    [Parameter(Mandatory)][string] $PrivateKey,
    [Parameter(Mandatory)][string] $Output,
    [string] $NotesFile,
    [switch] $Publish
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$repo = 'DA-Open/DAClaw'
$endpoint = "repos/$repo"
$branch = 'daraos-updates'
$Release = (Resolve-Path -LiteralPath $Release).Path
$Output = [IO.Path]::GetFullPath($Output)
$metadata = Get-Content -LiteralPath (Join-Path $Release 'release-artifacts.json') -Raw | ConvertFrom-Json
$tag = 'daraos-v' + $metadata.version
$parent = $null
$previous = $null

function Read-GitHub([string]$Route) {
    gh api "$endpoint/$Route" | ConvertFrom-Json
}

function Write-GitHub([string]$Route, $Body, [string]$Method = 'POST') {
    $Body | ConvertTo-Json -Depth 8 -Compress | gh api --method $Method "$endpoint/$Route" --input - | ConvertFrom-Json
}

if ($Publish) {
    if ($tag -cnotmatch '^daraos-v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$') { throw 'Invalid release tag.' }
    if ((Read-GitHub "commits/$tag").sha -cne $metadata.commit) { throw 'Tag must match the built commit.' }
    $comparison = Read-GitHub "compare/$tag...DaraOS"
    if ($comparison.merge_base_commit.sha -cne $metadata.commit) { throw 'Release is not part of DaraOS.' }
    $parent = (Read-GitHub "git/matching-refs/heads/$branch" |
        Where-Object { $_.ref -ceq "refs/heads/$branch" }).object.sha
    if ($parent) {
        $previous = Join-Path (Split-Path $Output -Parent) ('previous-' + [Guid]::NewGuid().ToString('N') + '.json')
        $old = Read-GitHub "contents/stable.json?ref=$parent"
        [IO.File]::WriteAllBytes($previous, [Convert]::FromBase64String($old.content))
    }
}
$signArgs = @($Release, $PrivateKey, $Output, [string]$NotesFile)
if ($previous) { $signArgs += $previous }
node (Join-Path $PSScriptRoot 'github-feed.cjs') @signArgs
if ($LASTEXITCODE) { throw 'Could not produce a verified channel.' }
if (!$Publish) { return }

# Never overwrite a release. A renewal only updates stable.json after proving
# both existing assets have exactly the digests of the signed build.
function Find-ReleaseId {
    # The single-tag public endpoint does not include drafts.
    $query = '.[] | select(.tag_name == "' + $tag + '") | .id'
    $ids = @(gh api "$endpoint/releases?per_page=100" --paginate --jq $query)
    if ($ids.Count -gt 1) { throw 'Resolve duplicate release drafts first.' }
    if ($ids.Count -eq 1) { return $ids[0] }
}
$id = Find-ReleaseId
$title = "DaraOS $($metadata.version)"
$record = Join-Path $Release 'release-artifacts.json'
if (!$id) {
    $files = @((Join-Path $Output 'DaraOS-Setup.exe'), (Join-Path $Release 'DaraOS-Web.zip'), $record)
    gh release create $tag @files --repo $repo --verify-tag --draft --title $title --notes 'DaraOS Windows x64 and Web'
    $id = Find-ReleaseId
}
if (!$id) { throw 'Release could not be found.' }
$published = Read-GitHub "releases/$id"
if ($published.prerelease -or $published.tag_name -cne $tag -or $published.name -cne $title -or
    $published.assets.Count -ne 3) { throw 'Unexpected release or incomplete draft. Review before retrying.' }
$info = @{ file='release-artifacts.json'; bytes=(Get-Item $record).Length; sha256=(Get-FileHash $record).Hash.ToLowerInvariant() }
foreach ($file in @($metadata.windows, $metadata.web, $info)) {
    $asset = @($published.assets | Where-Object name -CEQ $file.file)
    if ($asset.Count -ne 1 -or $asset[0].state -ne 'uploaded' -or $asset[0].size -ne $file.bytes -or
        $asset[0].digest -cne "sha256:$($file.sha256)") { throw 'Published bytes differ from the reviewed artifacts.' }
}
# One independent history containing only a signed pointer. A competing
# publisher cannot be overwritten: updating the ref requires a fast-forward.
$text = [IO.File]::ReadAllText((Join-Path $Output 'stable.json'))
$tree = Write-GitHub 'git/trees' @{ tree = @(@{ path = 'stable.json'; mode = '100644'; type = 'blob'; content = $text }) }
$parents = @()
if ($parent) { $parents += $parent }
$commit = Write-GitHub 'git/commits' @{ message = "Serve $tag"; tree = $tree.sha; parents = $parents }
if ($published.draft) {
    gh release edit $tag --repo $repo --verify-tag --draft=false --latest=false
    $live = Read-GitHub "releases/tags/$tag"
    if ($live.draft -or $live.prerelease -or $live.id -ne $id) { throw 'Could not verify the published release.' }
}
if ($parent) {
    $result = Write-GitHub "git/refs/heads/$branch" @{ sha = $commit.sha; force = $false } PATCH
} else {
    $result = Write-GitHub 'git/refs' @{ ref = "refs/heads/$branch"; sha = $commit.sha }
}
if ($result.object.sha -cne $commit.sha) { throw 'Could not confirm the channel commit.' }
Write-Output "Published $tag at $($commit.sha)"
