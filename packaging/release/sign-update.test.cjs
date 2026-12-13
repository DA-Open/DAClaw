'use strict';

const assert = require('node:assert/strict');
const { createHash, generateKeyPairSync } = require('node:crypto');
const fsp = require('node:fs/promises');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const { createUpdater, loadUpdateSettings } = require('../../desktop/updates.cjs');
const { signRelease } = require('./sign-update.cjs');

const build = { version: '2.0.1', commit: 'b'.repeat(40), api_compat: 'harness-v1', pg_schema: '0024' };
const assetName = 'DaraOS-Setup.exe';
const asset = Buffer.from('MZsynthetic-test-bytes');
const sha256 = createHash('sha256').update(asset).digest('hex');
const bytes = asset.length;

async function fixture(t) {
  const temp = await fsp.realpath(os.tmpdir());
  const root = await fsp.mkdtemp(path.join(temp, 'dara-signed-feed-'));
  t.after(async () => {
    assert.equal(path.dirname(root), temp);
    assert.match(path.basename(root), /^dara-signed-feed-[A-Za-z0-9]+$/);
    await fsp.rm(root, { recursive: true });
  });
  const artifacts = await fsp.mkdir(path.join(root, 'artifacts')).then(() => path.join(root, 'artifacts'));
  const { privateKey, publicKey } = generateKeyPairSync('ed25519');
  const key = path.join(root, 'ephemeral.pem');
  await fsp.writeFile(key, privateKey.export({ type: 'pkcs8', format: 'pem' }), { mode: 0o600 });
  const shared = { ...build, web_assets_sha256: 'c'.repeat(64) };
  await fsp.writeFile(path.join(artifacts, 'release-artifacts.json'), JSON.stringify({
    ...shared, manifest_version: 1, windows: { file: assetName, bytes, sha256 },
  }));
  await fsp.writeFile(path.join(artifacts, 'installer.json'), JSON.stringify({ ...shared, bytes, sha256 }));
  await fsp.writeFile(path.join(artifacts, assetName), asset);
  return { root, artifacts, key, publicKey, output: path.join(root, 'feed') };
}

test('the release signer produces a feed the actual updater checks and stages', async t => {
  const f = await fixture(t);
  const notesFile = path.join(f.root, 'notes.txt');
  await fsp.writeFile(notesFile, '修复示例。', 'utf8');
  const manifest = await signRelease(f.artifacts, f.key, f.output, { hours: 24, notesFile });
  assert.equal(manifest.asset.sha256, sha256);
  assert.deepEqual((await fsp.readdir(f.output)).sort(), [assetName, 'release-manifest.json', 'release-manifest.sig'].sort());
  const hits = [];
  const server = http.createServer(async (request, response) => {
    hits.push(request.url);
    const name = request.url.slice('/feed/'.length);
    if (![assetName, 'release-manifest.json', 'release-manifest.sig'].includes(name)) {
      response.writeHead(404).end();
      return;
    }
    response.end(await fsp.readFile(path.join(f.output, name)));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  await fsp.writeFile(path.join(f.root, 'dara-build.json'), JSON.stringify({
    ...build, version: '2.0.0', commit: 'a'.repeat(40), architecture: 'windows-x64',
  }));
  await fsp.writeFile(path.join(f.root, 'update-config.json'), JSON.stringify({
    feed_url: 'http://127.0.0.1:' + server.address().port + '/feed/',
    public_key: f.publicKey.export({ type: 'spki', format: 'pem' }), allow_loopback_http: true,
  }));
  const settings = loadUpdateSettings(f.root, '2.0.0', true);
  const updater = createUpdater(settings, { makeStage: () => fsp.mkdtemp(path.join(f.root, 'download-')) });
  const offer = await updater.check();
  assert.deepEqual(offer, { status: 'available', currentVersion: '2.0.0', version: '2.0.1', notes: '修复示例。' });
  assert(!hits.includes('/feed/' + assetName), 'Checking must not download the installer.');
  const downloaded = await updater.download(offer.version);
  assert.deepEqual(await fsp.readFile(downloaded.file), asset);
  const incompatible = createUpdater({ ...settings, build: { ...settings.build, pg_schema: '0023' } });
  await assert.rejects(incompatible.check(), { code: 'incompatible' });
});

test('the release signer refuses tampered installer bytes and in-artifact keys with no feed', async t => {
  const f = await fixture(t);
  const accidentalKey = path.join(f.artifacts, 'must-not-publish.pem');
  await fsp.copyFile(f.key, accidentalKey);
  await assert.rejects(signRelease(f.artifacts, accidentalKey, f.output), /outside the repository, artifacts and feed/);
  await assert.rejects(signRelease(f.artifacts, f.key, f.output, { hours: 721 }), /Validity/);
  await fsp.writeFile(path.join(f.artifacts, assetName), Buffer.from(asset.map((byte, index) => index > 3 ? byte ^ 1 : byte)));
  await assert.rejects(signRelease(f.artifacts, f.key, f.output), /digest differs/);
  await assert.rejects(fsp.lstat(f.output), { code: 'ENOENT' });
  assert.equal((await fsp.readdir(f.root)).filter(name => name.startsWith('.dara-update-')).length, 0);
});

test('an existing signed feed is never silently replaced', async t => {
  const f = await fixture(t);
  await fsp.mkdir(f.output);
  const sentinel = path.join(f.output, 'keep');
  await fsp.writeFile(sentinel, 'preserve');
  await assert.rejects(signRelease(f.artifacts, f.key, f.output), /fresh feed output/);
  assert.equal(await fsp.readFile(sentinel, 'utf8'), 'preserve');
});
