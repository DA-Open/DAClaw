"""Brand the pinned Electron application bundle and retain the upstream OS requirements."""
import plistlib
import sys
from pathlib import Path

bundle = Path(sys.argv[1])
info = bundle / "Contents/Info.plist"
data = plistlib.loads(info.read_bytes())
data.update(CFBundleName="DaraOS", CFBundleDisplayName="DaraOS", CFBundleExecutable="DaraOS",
            CFBundleIdentifier="org.daopen.daraos.desktop", CFBundleShortVersionString=sys.argv[2],
            CFBundleVersion=sys.argv[2], CFBundleIconFile="DaraOS.icns",
            NSAppleEventsUsageDescription="选取授权的项目文件夹，并在 Finder 中打开该文件夹。",
            NSDocumentsFolderUsageDescription="读取你选择的项目文档。",
            NSDesktopFolderUsageDescription="读取你选择的桌面项目。",
            NSDownloadsFolderUsageDescription="读取你选择的下载项目。")
info.write_bytes(plistlib.dumps(data))
