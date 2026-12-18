#!/bin/bash
# Run on the target Mac architecture from a clean commit.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ "$(uname -s)" == Darwin ]] || { echo "Build on macOS" >&2; exit 1; }
arch=$(uname -m)
case "$arch" in arm64|x86_64) ;; *) exit 1;; esac
out=${1:?Pass a fresh output directory}
mkdir "$out"
out=$(cd "$out" && pwd -P)
sha=$(git rev-parse HEAD)
work=$(mktemp -d /tmp/dara-build.XXXXXXXX)
trap 'rm -rf "$work"' EXIT
git archive "$sha" | tar -xf - -C "$work"
cd "$work"
version=$(tr -d '\r\n' < packaging/release/candidate-version.txt)
python3 packaging/release/check_surfaces.py
export VITE_DARA_RELEASE_VERSION="$version" VITE_DARA_RELEASE_COMMIT="$sha"
npm --prefix web ci --no-fund --no-audit --registry=https://registry.npmjs.org --replace-registry-host=always
npm --prefix web run build -- --outDir "$work/web-dist"
node packaging/release/release-assets.cjs create "$work" "$version" "$sha" "$work/web-dist" "$out/web-assets.json"
npm --prefix desktop ci --ignore-scripts --no-fund --no-audit --registry=https://registry.npmjs.org --replace-registry-host=always
node desktop/node_modules/electron/install.js
bundle="$work/DaraOS.app"
ditto desktop/node_modules/electron/dist/Electron.app "$bundle"
resources="$bundle/Contents/Resources"
rm "$resources/default_app.asar"
mkdir "$resources/app"
cp desktop/{main,bridge,local-runtime,contract,credentials,preload,evaluation-folder,updates,update-ui,update-windows}.cjs "$resources/app/"
node -e 'const pkg=require("./desktop/package.json");require("fs").writeFileSync(process.argv[1], JSON.stringify({name:pkg.name,main:pkg.main,productName:"DaraOS",version:process.env.VITE_DARA_RELEASE_VERSION}))' "$resources/app/package.json"
mv "$bundle/Contents/MacOS/Electron" "$bundle/Contents/MacOS/DaraOS"
python3 packaging/macos/info.py "$bundle" "$version"
root="$resources/dara"
mkdir -p "$root/app/agent" "$root/app/scripts/harness" "$root/app/tools" "$root/app/src" "$root/runtime"
mv web-dist "$root/"
cp LICENSE daclaw_constants.py "$root/app/"
cp -R agent/{data_agent,__init__.py} "$root/app/agent/"
cp tools/{patch_parser,__init__}.py "$root/app/tools/"
cp scripts/harness/{desktop_*,local_*,personal_device_bridge,remote_folder_bridge,evaluation_downloads}.py "$root/app/scripts/harness/"
cp scripts/harness/evaluation_downloads_sources.json "$root/app/scripts/harness/"
cp -R src/harness "$root/app/src/"
mkdir -p "$root/app/environments/benchmarks" "$root/app/packaging/release"
cp -R environments/benchmarks/harness_product "$root/app/environments/benchmarks/"
cp packaging/release/candidate-version.txt "$root/app/packaging/release/"
printf '%s\n' "$sha" > "$root/app/benchmark-revision.txt"

# Copy a relocatable, managed interpreter. The target computer needs no development tools.
uv python install 3.13.13 --install-dir "$work/cpython" --no-bin
ditto "$work"/cpython/cpython-3.13.13-macos-* "$root/runtime/python"
py="$root/runtime/python/bin/python3.13"
uv export --frozen --extra harness --extra harness-macos --extra feishu --no-dev --no-emit-project --no-header --format requirements-txt --output-file "$work/requirements.txt" >/dev/null
uv pip install --python "$py" --target "$root/runtime/python/lib/python3.13/site-packages" --link-mode copy --only-binary :all: --require-hashes -r "$work/requirements.txt"
"$py" -IB -c 'import asyncpg,duckdb,pandas,pyarrow,tzdata;from lark_oapi.ws import Client'
"$py" -IB packaging/macos/icon.py
iconutil -c icns "$work/DaraOS.iconset" -o "$resources/DaraOS.icns"

# PostgreSQL resolves share/ and lib/ relative to the relocated bin/ directory.
curl --fail --location --retry 3 -o pg.tar.bz2 https://ftp.postgresql.org/pub/source/v16.16/postgresql-16.16.tar.bz2
echo '9d5cd8633043b75740d5d59749c6b7365e6aeb53c47098b1a5e80bb18f87881a  pg.tar.bz2' | shasum -a 256 -c -
tar -xf pg.tar.bz2
(
  cd postgresql-16.16
  ./configure --quiet --prefix="$root/runtime/postgresql" --without-icu --without-readline --without-zlib
  make -s -j"$(sysctl -n hw.ncpu)"
  make -s install
  cp COPYRIGHT "$root/runtime/postgresql/"
)
python3 packaging/macos/relocate.py "$root/runtime/postgresql"
python3 packaging/macos/sign.py "$bundle"
codesign --verify --deep --strict "$bundle"
name="DaraOS-$version-macOS-$arch"
mkdir "$work/image"
mv "$bundle" "$work/image/"
ln -s /Applications "$work/image/Applications"
# A failed diskimages-helper can leave its target behind on hosted runners.
# Retry only creation. Never reuse a partial image or skip verification.
du -sh "$work/image"
df -h "$out"
for attempt in 1 2 3; do
  image="$work/image-$attempt.dmg"
  echo "Creating $name.dmg (attempt $attempt)"
  if hdiutil create -volname DaraOS -srcfolder "$work/image" -format UDZO "$image"; then
    mv "$image" "$out/$name.dmg"
    break
  fi
  if [[ "$attempt" == 3 ]]; then
    echo "DMG creation failed after $attempt attempts" >&2
    exit 1
  fi
  sleep "$((attempt * 5))"
done
hdiutil verify "$out/$name.dmg"
mkdir "$work/installed 跨平台"
mkdir "$work/mount"
hdiutil attach -readonly -nobrowse -mountpoint "$work/mount" "$out/$name.dmg"
trap 'hdiutil detach "$work/mount" && rm -rf "$work"' EXIT
ditto "$work/mount/DaraOS.app" "$work/installed 跨平台/DaraOS.app"
hdiutil detach "$work/mount"
trap 'rm -rf "$work"' EXIT
python3 packaging/macos/smoke.py "$work/installed 跨平台/DaraOS.app" "$work/user data"
(cd "$out" && shasum -a 256 "$name.dmg" | tee "$name.sha256")
