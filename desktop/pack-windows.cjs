'use strict';

const fs = require('node:fs');
const path = require('node:path');

const target = process.argv[2];
const releaseVersion = process.argv[3];
if (process.platform !== 'win32' || !target || !path.isAbsolute(target)
    || (releaseVersion !== undefined && !/^\d+\.\d+\.\d+$/.test(releaseVersion))) {
  console.error('Usage on Windows: npm run pack:win -- <absolute-empty-destination> [x.y.z]');
  process.exit(2);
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
for (const file of ['main.cjs', 'contract.cjs', 'bridge.cjs', 'credentials.cjs', 'preload.cjs', 'local-runtime.cjs']) {
  fs.copyFileSync(path.join(__dirname, file), path.join(application, file));
}
console.log('Created the Windows Electron shell directory.');
