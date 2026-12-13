# DaraOS Desktop for Windows x64

`DaraOS-Setup.exe` installs for the current Windows user. Launch **DaraOS Desktop** from the Start menu. The first launch creates a private local account and starts bundled PostgreSQL 16, the Harness API, Worker, Scheduler, and browser bridge. Services listen on assigned loopback ports. Closing the desktop stops the private processes.

The default installation path is `%LOCALAPPDATA%\Programs\DaraOS Desktop`. Account data, the database and local bridge state are stored separately under `%LOCALAPPDATA%\DaraOS-Desktop`. Ordinary upgrades and uninstallation preserve those data. Installed payloads are stored by version and source revision. A previous payload can be started after closing the current one when the database schema is compatible. Keep a private data backup before upgrading across database schema changes.

The **模型** settings page accepts the service URL, model, and API key for the local account. Chats and model-dependent data tasks need an enabled profile. Fixed column-frequency calculations can run without one. Device-backed writes need an explicitly authorized project and an operation confirmation. Reversible NTFS edits also need a protected private journal on the target volume. The desktop reports an unavailable private directory before allowing a write. Remote deployments continue to use the [explicit desktop configuration](../../desktop/README.md).

## Build

Use a Windows x64 development host with Git, Node/npm, PowerShell 7, uv and a redistributable Microsoft Visual C++ x64 runtime directory. The target user does not run these tools.

1. Check out a fixed source commit. Run `prepare-daraos-runtimes.ps1 -Cache <vendor-cache> -Output <fresh-ASCII-directory>`. Use the resulting `runtimes.json` to locate standalone CPython with Tk, PostgreSQL and the portable Inno compiler. Preparation extracts signed Python components and installs only hash-pinned wheels from the repository lock.
2. Run `build-daraos-desktop.ps1 -Revision <commit> -Version <x.y.z> -PythonRuntime <python-dir> -PostgresRuntime <pgsql-dir> -VcRuntime <x64-redist-CRT-dir> -InnoCompiler <ISCC.exe> -Output <fresh-build-dir>`. The source snapshot, payload file hashes, installer hash and signature status are recorded beside the executable.
3. Verify installation in a disposable current-user directory with a separate managed data directory. Exercise the actual shortcut target, account bootstrap, native folder selection and a restart before accepting the build. Recheck the original starting state after uninstall. An installer built without a signing certificate must be identified as unsigned.

Runtime sources are [the Python Software Foundation](https://www.python.org/downloads/release/python-31313/), [EDB's PostgreSQL binary archives](https://www.enterprisedb.com/download-postgresql-binaries), [Inno Setup](https://jrsoftware.org/inno-setup/downloads), and the [Microsoft C++ redistributable files](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files). The test build uses app-local Microsoft runtime DLLs supplied by a Visual Studio installation.
