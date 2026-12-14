# DAClaw macOS App and DMG

For the separate DaraOS Electron client, see [DaraOS for macOS](DaraOS-Desktop.md).

This folder builds the familiar macOS distribution shape:

```text
DAClaw.app
DAClaw-macOS-<version>.dmg
```

Users open the `.dmg`, drag `DAClaw.app` into Applications, then launch DAClaw like a normal macOS app.

## Runtime Layout

The app bundle contains a read-only payload:

```text
DAClaw.app/Contents/Resources/payload
```

On first launch, the app copies that payload into:

```text
~/Library/Application Support/DAClaw/app
```

Then it creates a private virtual environment:

```text
~/Library/Application Support/DAClaw/app/venv
```

DAClaw dependencies are installed into that venv only. The user's base Python environment is not modified.

## Requirements For This Preview

- macOS 12 or newer
- Internet access during first launch

Python, Node.js, npm, and Git are build-time tools only. Users do not need them.
The `.app` bundle includes an arm64 Python runtime for Apple Silicon Macs.
The app's `CFBundleExecutable` is a native arm64 launcher, and the release
build fails if any executable Mach-O file inside the bundle lacks an arm64
slice. The generated bundle also includes:

```text
DAClaw.app/Contents/Resources/build-architecture-report.txt
```

Use that report to confirm which binaries were packaged.

## Build

From the repository root on macOS:

```bash
packaging/macos/build-app.sh --version 0.1.0
```

Outputs:

```text
packaging/macos/dist/DAClaw-macOS-0.1.0.zip
packaging/macos/dist/DAClaw-macOS-0.1.0.dmg
```

To use an existing `daclaw_cli/web_dist`:

```bash
packaging/macos/build-app.sh --version 0.1.0 --skip-web-build
```

To build without bundling Python, for developer-only testing:

```bash
packaging/macos/build-app.sh --version 0.1.0 --no-bundle-python
```

## Private Volcengine Ark Defaults

To build a private app that seeds Volcengine Ark as the default provider:

```bash
export DACLAW_DEFAULT_ARK_API_KEY="<your-private-ark-key>"
export DACLAW_DEFAULT_ARK_MODEL="doubao-seed-2-0-pro-260215"
packaging/macos/build-app.sh --version 0.1.0 --include-volcengine-ark-defaults
```

The preset uses:

```text
base_url: https://ark.cn-beijing.volces.com/api/v3
model: <your Ark model value, e.g. doubao-seed-2-0-pro-260215 or ep-...>
key env: ARK_API_KEY
```

Use the exact Ark model value your account can call. For model-ID based access,
that can be a value like `doubao-seed-2-0-pro-260215`; for endpoint-based
deployments, use the `ep-...` endpoint ID.

Do not commit or publicly upload a build that contains a shared private API key unless that is intentional.

## Uninstall

Remove the app:

```text
Drag DAClaw.app to Trash
```

Optional runtime cleanup:

```bash
rm -rf "$HOME/Library/Application Support/DAClaw"
```

Optional user data cleanup:

```bash
rm -rf "$HOME/.daclaw"
```

By default, user configuration and sessions are preserved.

## Signing

The build script applies ad-hoc signing when `codesign` is available. For public distribution, use Apple Developer ID signing and notarization.
