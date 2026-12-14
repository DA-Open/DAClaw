# DaraOS signed desktop update feed

## Windows desktop and GitHub Releases

The unified Windows build embeds the *public* trust configuration from the selected revision's `packaging/release/github-update.json`. Override it with `-UpdateConfigFile` only for a separately trusted distribution or an isolated trial. The standalone shell without a configuration reports that updates are unavailable. Install a configured build manually once to get started.

Settings → 版本 → 检查更新 is the only entry for desktop checks. Launching the app or opening Settings never contacts the feed. 一键更新 consents to downloading, verifying, closing the running app, updating a registered per-user installation in place and restarting it. 暂不更新 leaves it running and performs no installer download. In an ordinary browser the same section compares the executing bundle with the same site's `/assets/dara-release.json`. Only refreshing that site is offered. The browser cannot install an EXE.

The stable channel is one signed envelope at `https://raw.githubusercontent.com/DA-Open/DAClaw/daraos-updates/stable.json`. It contains the exact manifest text and its detached Ed25519 signature. Treat 404 before the first offer as an empty channel. A missing channel after a recorded offer is an error. The updater derives a fixed GitHub Releases download path from the signed version. Only this download may follow one HTTPS 302 to the approved GitHub asset hosts. A browser or renderer never supplies a package URL. The client neither uses a GitHub token nor relies on the repository's latest release.

### Operator release

1. Review the commit on `DaraOS`, increment `candidate-version.txt` before building, and run the unified Windows/Web workflow. The tag must be `daraos-vX.Y.Z` on the exact reviewed commit. Keep the existing PKCS#8 Ed25519 signing key with its release operator. Do not generate a new key between versions. Source, build artifacts and public channels must never contain the private key.
2. Run `publish-github.ps1` on the unified artifact directory. The default signs and validates locally. Use a **new** output directory each time. Check both build hashes and the candidate's compatibility metadata. Keep the complete unified build for renewals.

```powershell
./packaging/release/publish-github.ps1 -Release $release -PrivateKey $signingKeyPath -Output $freshDirectory -NotesFile $releaseNotes
```

3. After approval, run the same command with a fresh destination and `-Publish`. This requires PowerShell 7.3+, Node 24, GitHub CLI authorized for repository contents, and an existing matching tag. The script checks tag ancestry, verifies the previous channel, publishes both files to the named release with `--latest=false`, verifies GitHub's asset sizes and SHA-256 digests and only then advances the separate `daraos-updates` branch. It never force-pushes or overwrites an installer. A failed channel update can be retried with the original build. Retain the previous version until the public pointer and the download have both been verified. An independent Web site must still deploy the ZIP with its matching services.
4. For automated publication, a repository administrator must restrict the `daraos-release` environment to reviewed release tags, set required reviewers and protect the tag pattern. Configure its `DARAOS_SIGNING_KEY` secret with the matching PEM and set repository variable `DARAOS_ENABLE_RELEASES=true` only when authorized. Only a matching pushed tag can then request publication. Branch pushes and manual builds just create artifacts. The approval job downloads the build from its own workflow run and checks the SHA and version. No signing key is required to build or test.
5. The signed window is 30 days. To keep offering the same build, re-run the operator publication command within 30 days against the **exact same original artifacts**. Regenerating an installer with the same version is rejected. No scheduled renewal is enabled. For a changed schema or API, use a reviewed manual upgrade with a backup. Automatic publication requires the current DaraOS tip. A draft with missing or unexpected files blocks publication until the operator reconciles it.

## Prepare a separate direct HTTPS or loopback feed

1. Choose a new version in the source. Keep the Windows architecture, `api_compat`, and `pg_schema` equal to those used by already installed versions in this update channel. Use the ordinary installation and database migration procedure when the schema changes. The automatic updater intentionally refuses cross-schema packages.
2. Use an operator-held Ed25519 PEM private key outside the repository and release directories. Export only its public key in SPKI PEM format for the desktop's build-time `update-config.json`. The JSON has `feed_url` and `public_key` fields. Use your trusted HTTPS feed URL with a trailing slash. For a dedicated local test build only, `allow_loopback_http: true` permits the numeric `http://127.0.0.1:<port>/...` feed. Keep the test trust configuration separate from distribution builds.
3. Build the normal release and pass this public configuration to `build-daraos-release.ps1 -UpdateConfigFile`. Review the version, commit, API label, schema, and Windows installer digest in the two build manifests. The feed signing tool checks that these manifests agree and hashes the staged installer before signing.

```powershell
node packaging/release/sign-update.cjs <unified-release-directory> <private-key.pem> <fresh-feed-directory> --hours 24 --notes-file <release-notes.txt>
```

The validity can be 1 to 720 hours and defaults to 24. Omit `--notes-file` for no notes. The output consists of `release-manifest.json`, `release-manifest.sig`, and the verified `DaraOS-Setup.exe`. The tool signs the exact UTF-8 manifest bytes. The key and source release stay outside the output. The signature protects what clients download from this feed. Windows Authenticode remains an independent installer property.

## Serve an already signed feed

For local verification, use a private HTTP server explicitly bound to 127.0.0.1 and serving the new directory at the configured URL. For an operator-managed distribution site, expose those three files together on the chosen HTTPS feed without redirects or content encoding. The tool does not start or change a server and does not push anything. When moving a feed, make the installer available before the signed manifest and switch the feed directory as a unit where supported. During validation, checking shows the candidate and downloads only after the user chooses to install.

If a supplied feed expires, renew the manifest for those exact installer bytes. If a shipped candidate must be repaired, build and sign a higher patch version; clients may already have recorded the original version and installer digest. Test keys and test feed URLs belong only in disposable builds.
