'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { updateTrustFile } = require('./updates.cjs');

const target = process.argv[2];
const releaseVersion = process.argv[3];
const updateConfig = process.argv[4];
if (process.platform !== 'win32' || !target || !path.isAbsolute(target)
    || (releaseVersion !== undefined && !/^\d+\.\d+\.\d+$/.test(releaseVersion))
    || (updateConfig !== undefined && (!releaseVersion || !path.isAbsolute(updateConfig)))
    || process.argv.length > 5) {
  console.error('Usage on Windows: npm run pack:win -- <absolute-empty-destination> [x.y.z] [absolute-update-config]');
  process.exit(2);
}
let trust;
if (updateConfig !== undefined) {
  try {
    trust = updateTrustFile(updateConfig);
  } catch {
    console.error('Invalid desktop update source or Ed25519 public key.');
    process.exit(2);
  }
}

const binary = require('electron');
const runtime = path.dirname(binary);
const output = path.resolve(target);
if (output.toLowerCase().startsWith(runtime.toLowerCase() + path.sep)
    || output.toLowerCase() === runtime.toLowerCase()) {
  console.error('Choose a destination outside the installed Electron runtime.');
  process.exit(2);
}

// Use a fresh directory, leaving any previous build in place.
fs.mkdirSync(output);
fs.cpSync(runtime, output, {
  recursive: true,
  filter: (source) => source !== path.join(runtime, 'resources', 'default_app.asar'),
});
fs.renameSync(path.join(output, path.basename(binary)), path.join(output, 'DaraOS.exe'));
const application = path.join(output, 'resources', 'app');
fs.mkdirSync(application);
const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, 'package.json'), 'utf8'));
if (releaseVersion !== undefined) manifest.version = releaseVersion;
fs.writeFileSync(path.join(application, 'package.json'), JSON.stringify(manifest, null, 2) + '\n');
for (const file of ['main.cjs', 'contract.cjs', 'bridge.cjs', 'credentials.cjs', 'preload.cjs', 'local-runtime.cjs',
  'evaluation-folder.cjs', 'updates.cjs', 'update-ui.cjs', 'update-windows.cjs', 'update-handoff.ps1']) {
  fs.copyFileSync(path.join(__dirname, file), path.join(application, file));
}
if (trust) fs.writeFileSync(path.join(application, 'update-config.json'), JSON.stringify(trust, null, 2) + '\n');
console.log('Created the Windows Electron shell directory.');
