# DaraOS for macOS

Build on a Mac running the target architecture, with Xcode Command Line Tools, Node.js 24, Python 3.10+ and uv installed. Commit changes first. The build uses a clean snapshot of HEAD. In a checkout run

```sh
bash packaging/macos/build.sh "$HOME/DaraOS-build-$(git rev-parse --short HEAD)"
```

The build produces a DMG for Apple Silicon (arm64) or Intel (x86_64). It includes the existing Electron client, versioned Web build, locked Python runtime and dependencies, and PostgreSQL 16. The customer Mac needs no Homebrew, external database or server. The app uses the existing desktop account, browser pairing and project APIs against its own local data.

## Install and check

1. Verify the DMG checksum against the build log. Open the matching image, drag DaraOS to Applications and eject the image. Launch the copy in Applications. This internal build has an ad hoc signature. It lacks Developer ID signing and Apple notarization. Gatekeeper can block downloaded builds. Use a locally built copy or a signed and notarized release where required.
2. Use Projects to select a disposable local folder. Check cancel, approve, Finder reveal and a read-only preview. File modifications and exports requiring the Windows NTFS transaction journal remain unavailable. Standard uploads are separate.
3. Quit with Command-Q and reopen. Verify that the account and projects persist. To upgrade, quit and replace the application. Personal data stays in `~/Library/Application Support/DaraOS-Desktop`. Keep a backup before upgrading. Windows update feeds are disabled on Mac.

## CI

The macOS jobs verify the app signature and boot a relocated copy with a disposable profile twice. They check the managed account response, PostgreSQL shutdown and identity persistence. Native picker prompts, Finder and privacy approvals still require an interactive Mac.

The DaraOS macOS workflow runs for relevant pull requests and pushes to `DaraOS`. It creates no public release. Set the repository variable `DARA_MAC_RECIPIENT` to an age X25519 **public** recipient for automatic collection. A manual recipient takes precedence. A PR's `Dara-Mac-Recipient` commit trailer is a fallback when the variable is unset. With no recipient the workflow validates and discards the image.

After a successful build the maintainer can download the encrypted image and checksum for seven days. Keep the private identity outside the checkout and CI. In an empty directory, use `arm64` for Apple Silicon or `x86_64` for Intel.

```sh
gh run download RUN_ID --repo DA-Open/DAClaw --name dara-mac-arm64
for file in *.dmg.age; do
  age -d -i /path/to/identity -o "${file%.age}" "$file"
done
shasum -a 256 -c *.sha256
```

Compare the digest with the corresponding build log before sharing the verified DMG privately. Testers only need the matching DMG.
