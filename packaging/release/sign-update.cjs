'use strict';

const assert = require('node:assert/strict');
const { createHash, createPrivateKey, sign } = require('node:crypto');
const fs = require('node:fs');
const fsp = require('node:fs/promises');
const path = require('node:path');
const { parseArgs } = require('node:util');

const assetName = 'DaraOS-Setup.exe';
const maxAsset = 512 * 1024 * 1024;
const maxHours = 30 * 24;
const buildFields = ['version', 'commit', 'api_compat', 'pg_schema'];

function contained(root, filename) {
  const relative = path.relative(root, filename);
  return relative === '' || (!path.isAbsolute(relative) && relative !== '..' && !relative.startsWith('..' + path.sep));
}

async function smallFile(filename, maxBytes) {
  const stat = await fsp.lstat(filename);
  assert(stat.isFile() && stat.size > 0 && stat.size <= maxBytes, 'Expected a small regular metadata file.');
  const bytes = await fsp.readFile(filename);
  assert(bytes.length <= maxBytes, 'Metadata size changed while reading.');
  return bytes;
}

async function readBuild(release) {
  async function json(name) {
    return JSON.parse((await smallFile(path.join(release, name), 16_384)).toString('utf8').replace(/^\uFEFF/, ''));
  }
  const metadata = await json('release-artifacts.json');
  const installer = await json('installer.json');
  assert(metadata.manifest_version === 1 && installer.web_assets_sha256 === metadata.web_assets_sha256,
    'The installer and release must come from the same unified Web/Windows build.');
  assert(buildFields.every(field => installer[field] === metadata[field]), 'Installer and release identity differ.');
  assert(buildFields.every(field => typeof metadata[field] === 'string'), 'Invalid release identity types.');
  assert(/^(?:0|[1-9]\d{0,4})(?:\.(?:0|[1-9]\d{0,4})){2}$/.test(metadata.version)
    && metadata.version.split('.').every(value => Number(value) <= 65535), 'Invalid release version.');
  assert(/^[a-f0-9]{40}$/.test(metadata.commit) && /^[a-z][a-z0-9-]{0,31}$/.test(metadata.api_compat)
    && /^[a-z0-9][a-z0-9_]{0,63}$/.test(metadata.pg_schema), 'Invalid release identity.');
  assert(/^[a-f0-9]{64}$/.test(metadata.web_assets_sha256), 'Missing shared Web asset hash.');
  assert(metadata.windows?.file === assetName && metadata.windows.bytes === installer.bytes
    && metadata.windows.sha256 === installer.sha256 && /^[a-f0-9]{64}$/.test(installer.sha256)
    && Number.isSafeInteger(installer.bytes) && installer.bytes > 2 && installer.bytes <= maxAsset,
  'The two manifests must record the same bounded Windows installer.');
  return metadata;
}

async function verifyInstaller(filename, documented) {
  const candidate = await fsp.lstat(filename);
  assert(candidate.isFile() && candidate.size === documented.bytes, 'The staged Windows installer size differs.');
  const hash = createHash('sha256');
  let bytes = 0;
  for await (const block of fs.createReadStream(filename)) {
    if (bytes === 0) assert(block[0] === 0x4d && block[1] === 0x5a, 'The Windows installer is not a PE file.');
    bytes += block.length;
    assert(bytes <= documented.bytes, 'The Windows installer grew while checking.');
    hash.update(block);
  }
  assert(bytes === documented.bytes && hash.digest('hex') === documented.sha256,
    'The staged Windows installer digest differs.');
}

async function signRelease(release, privateKeyFilename, output, { hours = 24, notesFile, now = Date.now() } = {}) {
  assert(Number.isInteger(hours) && hours >= 1 && hours <= maxHours, 'Validity must be 1 to 720 hours.');
  release = await fsp.realpath(release);
  const outputParent = await fsp.realpath(path.dirname(path.resolve(output)));
  output = path.join(outputParent, path.basename(path.resolve(output)));
  await assert.rejects(fsp.lstat(output), { code: 'ENOENT' }, 'Choose a fresh feed output directory.');
  const keyPath = await fsp.realpath(privateKeyFilename);
  const repo = await fsp.realpath(path.join(__dirname, '../..'));
  assert(!contained(repo, keyPath) && !contained(release, keyPath) && !contained(output, keyPath),
    'The private key must be outside the repository, artifacts and feed directory.');
  const keyBytes = await smallFile(keyPath, 4096);
  let privateKey;
  try {
    privateKey = createPrivateKey(keyBytes);
  } finally {
    keyBytes.fill(0);
  }
  assert(privateKey.asymmetricKeyType === 'ed25519', 'An Ed25519 private key is required.');
  const metadata = await readBuild(release);
  const installer = path.join(release, assetName);
  const stat = await fsp.lstat(installer);
  assert(stat.isFile() && stat.size === metadata.windows.bytes, 'Unexpected Windows installer file.');

  const releaseNotes = notesFile
    ? new TextDecoder('utf-8', { fatal: true }).decode(await smallFile(notesFile, 4800)).trim()
    : '';
  assert(releaseNotes.length <= 1200 && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\u202a-\u202e\u2066-\u2069]/.test(releaseNotes),
    'Release notes do not meet the desktop update format.');
  const manifest = {
    ...Object.fromEntries(buildFields.map(field => [field, metadata[field]])),
    architecture: 'windows-x64',
    issued_at: new Date(now).toISOString(),
    expires_at: new Date(now + hours * 3_600_000).toISOString(),
    asset: { name: assetName, bytes: metadata.windows.bytes, sha256: metadata.windows.sha256 },
    ...(releaseNotes ? { notes: releaseNotes } : {}),
  };
  const payload = Buffer.from(JSON.stringify(manifest, null, 2) + '\n');
  const stage = await fsp.mkdtemp(path.join(outputParent, '.dara-update-'));
  try {
    const copied = path.join(stage, assetName);
    await fsp.copyFile(installer, copied, fs.constants.COPYFILE_EXCL);
    await verifyInstaller(copied, metadata.windows);
    await fsp.writeFile(path.join(stage, 'release-manifest.json'), payload, { flag: 'wx' });
    await fsp.writeFile(path.join(stage, 'release-manifest.sig'), sign(null, payload, privateKey).toString('base64') + '\n',
      { flag: 'wx' });
    await fsp.rename(stage, output);
  } catch (problem) {
    for (const name of [assetName, 'release-manifest.json', 'release-manifest.sig']) {
      await fsp.unlink(path.join(stage, name)).catch(() => {});
    }
    await fsp.rmdir(stage).catch(() => {});
    throw problem;
  }
  return manifest;
}

async function main() {
  const { values, positionals } = parseArgs({ allowPositionals: true, options: {
    hours: { type: 'string', default: '24' },
    'notes-file': { type: 'string' },
  } });
  assert(positionals.length === 3, 'Usage: node sign-update.cjs RELEASE_DIR PRIVATE_KEY NEW_FEED_DIR [--hours 24] [--notes-file NOTES]');
  const manifest = await signRelease(...positionals, { hours: Number(values.hours), notesFile: values['notes-file'] });
  console.log(JSON.stringify(manifest, null, 2));
}

if (require.main === module) {
  main().catch(problem => {
    console.error(problem.message);
    process.exitCode = 1;
  });
}

module.exports = { signRelease };
