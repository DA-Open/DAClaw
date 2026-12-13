'use strict';

const assert = require('node:assert/strict');
const { createHash, generateKeyPairSync, sign } = require('node:crypto');
const fs = require('node:fs/promises');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { createUpdater, loadUpdateSettings, releasePin, updateTrustFile } = require('../updates.cjs');
const { createUpdateUi } = require('../update-ui.cjs');
const { makeUpdateStage, prepareInstaller } = require('../update-windows.cjs');

const now = Date.parse('2026-12-14T10:00:00Z');
const build = {
  version: '0.2.3', commit: 'a'.repeat(40), architecture: 'windows-x64', api_compat: 'harness-v1', pg_schema: '0024',
};
const nextVersion = '0.2.10';
const assetName = 'DaraOS-Setup-' + nextVersion + '.exe';
const payload = Buffer.from('test-only installer bytes, never executed');

function sha(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

async function testFolder(t) {
  const temp = await fs.realpath(os.tmpdir());
  const root = await fs.mkdtemp(path.join(temp, 'dara-p1b-test-'));
  t.after(async () => {
    assert.equal(await fs.realpath(root), root);
    assert.equal(path.dirname(root), temp);
    assert.match(path.basename(root), /^dara-p1b-test-[A-Za-z0-9]+$/);
    await fs.rm(root, { recursive: true });
  });
  return root;
}

async function testFeed(t) {
  const root = await testFolder(t);
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const response = {};
  const hits = [];
  const server = http.createServer((req, res) => {
    hits.push({ url: req.url, auth: req.headers.authorization, cookie: req.headers.cookie });
    const row = response[req.url] || { status: 404, body: '' };
    res.writeHead(row.status ?? 200, row.headers ?? {});
    res.end(row.body);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => {
    if (server.listening) server.close(resolve);
    else resolve();
  }));
  const url = 'http://127.0.0.1:' + server.address().port + '/update/';
  const trust = { feed_url: url, public_key: publicKey.export({ type: 'spki', format: 'pem' }), allow_loopback_http: true };
  await fs.writeFile(path.join(root, 'update-config.json'), JSON.stringify(trust));
  await fs.writeFile(path.join(root, 'dara-build.json'), JSON.stringify(build));
  const settings = loadUpdateSettings(root, build.version, true);
  assert.equal(settings.status, 'configured');
  const release = {
    ...build, version: nextVersion, commit: 'b'.repeat(40),
    issued_at: '2026-12-14T09:00:00Z', expires_at: '2026-12-15T09:00:00Z',
    asset: { name: assetName, bytes: payload.length, sha256: sha(payload) }, notes: 'Synthetic release',
  };
  function setManifest(overrides, signingKey = privateKey) {
    const bytes = Buffer.from(JSON.stringify({ ...release, ...overrides }) + '\n');
    response['/update/release-manifest.json'] = { body: bytes };
    response['/update/release-manifest.sig'] = { body: sign(null, bytes, signingKey).toString('base64') };
  }
  setManifest();
  response['/update/' + assetName] = { body: payload };
  const makeStage = () => fs.mkdtemp(path.join(root, 'stage-'));
  const updater = () => createUpdater(settings, { clock: () => now, makeStage, pin: releasePin(root, settings.trust) });
  return { root, settings, updater, trust, release, hits, response, setManifest, privateKey, server };
}

test('disabled and invalid build-time trust make no requests, even for a reachable synthetic feed', async t => {
  const f = await testFeed(t);
  assert.equal((await createUpdater(loadUpdateSettings(f.root, build.version, false)).check()).status, 'unconfigured');
  await fs.unlink(path.join(f.root, 'update-config.json'));
  assert.equal((await createUpdater(loadUpdateSettings(f.root, build.version, true)).check()).status, 'unconfigured');
  assert.deepEqual(f.hits, []);
  for (const trust of [
    { ...f.trust, allow_loopback_http: false },
    { ...f.trust, feed_url: f.trust.feed_url.replace('127.0.0.1', '127.1') },
    { ...f.trust, feed_url: f.trust.feed_url.replace('/update/', '/update/?secret=synthetic') },
    { ...f.trust, public_key: f.privateKey.export({ type: 'pkcs8', format: 'pem' }) },
    { ...f.trust, private_key: 'synthetic' },
  ]) {
    const filename = path.join(f.root, 'update-config.json');
    await fs.writeFile(filename, JSON.stringify(trust));
    assert.throws(() => updateTrustFile(filename), { code: 'config' });
    assert.equal((await createUpdater(loadUpdateSettings(f.root, build.version, true)).check()).status, 'config');
  }
  assert.deepEqual(f.hits, []);
});

test('checks a signed higher summary first, downloads only explicitly and rechecks cached bytes for retry', async t => {
  const f = await testFeed(t);
  const service = f.updater();
  await assert.rejects(service.download(nextVersion), { code: 'manifest' });
  assert.deepEqual(await service.check(), {
    status: 'available', currentVersion: '0.2.3', version: nextVersion, notes: 'Synthetic release',
  });
  assert.equal(f.hits.some(({ url }) => url.endsWith('.exe')), false);
  const first = await service.download(nextVersion);
  assert.deepEqual(await fs.readFile(first.file), payload);
  assert.deepEqual(await service.download(nextVersion), first);
  assert.equal(f.hits.filter(({ url }) => url.endsWith('.exe')).length, 1);
  await fs.writeFile(first.file, Buffer.from('bad content'));
  const next = await service.download(nextVersion);
  assert.notEqual(next.file, first.file);
  assert.deepEqual(await fs.readFile(next.file), payload);
  assert.equal(f.hits.filter(({ url }) => url.endsWith('.exe')).length, 2);
  assert.ok(f.hits.every(hit => !hit.auth && !hit.cookie));
});

test('rejects unsigned changes, wrong key, expired metadata and incompatible schema/API', async t => {
  const f = await testFeed(t);
  const service = f.updater();
  f.response['/update/release-manifest.json'].body = Buffer.from('{"synthetic":true}');
  await assert.rejects(service.check(), { code: 'signature' });
  f.setManifest({}, generateKeyPairSync('ed25519').privateKey);
  await assert.rejects(service.check(), { code: 'signature' });
  f.setManifest({ issued_at: '2026-12-14T07:00:00Z', expires_at: '2026-12-14T09:00:00Z' });
  await assert.rejects(service.check(), { code: 'expired' });
  f.setManifest({ pg_schema: '0025' });
  await assert.rejects(service.check(), { code: 'incompatible' });
  f.setManifest({ api_compat: 'harness-v2' });
  await assert.rejects(service.check(), { code: 'incompatible' });
  f.setManifest({ architecture: 'windows-arm64' });
  await assert.rejects(service.check(), { code: 'incompatible' });
  f.setManifest({ asset: { ...f.release.asset, name: '../DaraOS-Setup.exe' } });
  await assert.rejects(service.check(), { code: 'manifest' });
  assert.equal(f.hits.some(({ url }) => url.endsWith('.exe')), false);
});

test('rejects downgrade and duplicate version changes after restart while allowing the installed release', async t => {
  const f = await testFeed(t);
  f.setManifest({ version: '0.2.2' });
  await assert.rejects(f.updater().check(), { code: 'rollback' });
  f.setManifest({ version: build.version, commit: build.commit });
  assert.equal((await f.updater().check()).status, 'current');
  f.setManifest();
  assert.equal((await f.updater().check()).version, nextVersion);
  f.setManifest({ version: '0.2.9' });
  await assert.rejects(f.updater().check(), { code: 'rollback' });
  f.setManifest({ asset: { ...f.release.asset, sha256: 'c'.repeat(64) } });
  await assert.rejects(f.updater().check(), { code: 'rollback' });
  f.setManifest();
  assert.equal((await f.updater().check()).version, nextVersion);
});

test('rejects invalid payload length/digest and redirects, allows retry with verified bytes, and handles offline', async t => {
  const f = await testFeed(t);
  const service = f.updater();
  await service.check();
  const route = '/update/' + assetName;
  f.response[route] = { body: Buffer.from('unexpected short bytes') };
  await assert.rejects(service.download(nextVersion), { code: 'integrity' });
  f.response[route] = { body: Buffer.alloc(payload.length) };
  await assert.rejects(service.download(nextVersion), { code: 'integrity' });
  f.response[route] = { status: 302, headers: { Location: '/unexpected' }, body: '' };
  await assert.rejects(service.download(nextVersion), { code: 'network' });
  assert.equal(f.hits.some(({ url }) => url === '/unexpected'), false);
  assert.equal((await fs.readdir(f.root)).filter(name => name.startsWith('stage-')).length, 0);
  f.response[route] = { body: payload };
  const staged = await service.download(nextVersion);
  assert.deepEqual(await fs.readFile(staged.file), payload);
  await new Promise(resolve => f.server.close(resolve));
  await assert.rejects(service.check(), { code: 'network' });
});

test('startup and manual checks are serialized and download/installation requires affirmative user response', async () => {
  const effects = [];
  let allow = false;
  const ui = createUpdateUi({
    updater: {
      async check() {
        effects.push('check');
        return { status: 'available', version: nextVersion, currentVersion: build.version, notes: '' };
      },
      async download(version) {
        effects.push('download ' + version);
        return { version };
      },
    },
    async confirm(params) {
      assert.equal(params.buttons[0], '暂不更新');
      assert.equal(params.buttons[1], '安装并退出');
      effects.push('offer');
      return Number(allow);
    },
    async startInstaller(file) { effects.push('install ' + file.version); },
    onState() {},
  });
  await Promise.all([ui.check(false), ui.check(true)]);
  assert.deepEqual(effects, ['check', 'offer']);
  allow = true;
  await ui.check(true);
  assert.deepEqual(effects, ['check', 'offer', 'check', 'offer', 'download ' + nextVersion, 'install ' + nextVersion]);
});

test('Windows private stage and native handoff pin the own process and retain locked bytes before approval', {
  skip: process.platform !== 'win32',
}, async t => {
  const root = await testFolder(t);
  const directory = await makeUpdateStage(root);
  const file = path.join(directory, assetName);
  await fs.writeFile(file, payload);
  const update = { directory, file, digest: sha(payload), size: payload.length, expires: Date.now() + 120_000 };
  await assert.rejects(prepareInstaller({ ...update, digest: 'a'.repeat(64) }), { code: 'handoff' });
  const handoff = await prepareInstaller(update);
  try {
    await assert.rejects(fs.writeFile(file, Buffer.from('would alter a READY package')));
  } finally {
    // Abort without GO. These fixture bytes must never be executed.
    handoff.abort();
  }
  for (let attempt = 0; attempt < 50; attempt++) {
    try {
      await fs.unlink(file);
      break;
    } catch (problem) {
      if (attempt === 49) throw problem;
      await new Promise(resolve => setTimeout(resolve, 50));
    }
  }
});
