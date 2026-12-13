# DaraOS signed desktop update feed

Build Web and the Windows installer together first. The artifact workflow and local build create files only. An installer built without `-UpdateConfigFile` shows that updates are unconfigured and sends no update requests.

## Prepare an update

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
