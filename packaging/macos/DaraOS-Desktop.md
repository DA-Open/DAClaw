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

No public release is created. By default CI discards the installer. For private collection use an age X25519 public recipient in the manual workflow input or the optional `Dara-Mac-Recipient` commit trailer. Only the encrypted DMG is uploaded for one day. Keep the identity file outside the checkout and decrypt locally with `age -d -i <identity-file> -o DaraOS.dmg DaraOS.dmg.age`.
