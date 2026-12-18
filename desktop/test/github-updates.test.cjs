'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createHash, generateKeyPairSync, sign } = require('node:crypto');
const { EventEmitter } = require('node:events');
const fs = require('node:fs/promises');
const https = require('node:https');
const { Readable } = require('node:stream');
const os = require('node:os');
const path = require('node:path');
const { githubFeed, createUpdater, updateTrustFile } = require('../updates.cjs');

const { privateKey, publicKey } = generateKeyPairSync('ed25519');
const build = { version: '0.2.5', commit: 'a'.repeat(40), architecture: 'windows-x64', pg_schema: '0028', api_compat: 'harness-v1' };
const setup = Buffer.from('MZ sample');
const release = { ...build, version: '0.2.6', commit: 'b'.repeat(40),
  issued_at: '2026-12-14T00:00:00Z', expires_at: '2026-12-20T00:00:00Z',
  asset: { name: 'DaraOS-Setup.exe', bytes: setup.length, sha256: createHash('sha256').update(setup).digest('hex') } };
const installer = 'https://github.com/DA-Open/DAClaw/releases/download/daraos-v0.2.6/DaraOS-Setup.exe';
const cdn = 'https://release-assets.githubusercontent.com/asset?temporary=yes';

function envelope(value) {
  const manifest = JSON.stringify(value);
  return JSON.stringify({ manifest, signature: sign(null, Buffer.from(manifest), privateKey).toString('base64') });
}

function fixture(t) {
  const rows = new Map([
    [githubFeed + 'stable.json', [200, envelope(release)]],
    [installer, [302, '', cdn]],
    [cdn, [200, setup]],
  ]);
  const hits = [];
  t.mock.method(https, 'get', (url, options, callback) => {
    assert.deepEqual(Object.keys(options.headers).sort(), ['Accept-Encoding', 'User-Agent']);
    hits.push(url.href);
    const [statusCode, body, location] = rows.get(url.href);
    queueMicrotask(() => callback(Object.assign(Readable.from([Buffer.from(body)]), { statusCode, headers: { location } })));
    return new EventEmitter();
  });
  const service = createUpdater({ status: 'configured', currentVersion: build.version, build,
    trust: { url: new URL(githubFeed), key: publicKey } }, {
    clock: () => Date.parse('2026-12-15T00:00:00Z'),
    makeStage: () => fs.mkdtemp(path.join(os.tmpdir(), 'dara-github-')),
  });
  return { rows, hits, service };
}

test('channel is empty until initialized, then one signed check and only a confirmed asset request', async t => {
  assert.equal(updateTrustFile(path.join(__dirname, '../../packaging/release/github-update.json')).feed_url, githubFeed);
  const { rows, hits, service } = fixture(t);
  rows.set(githubFeed + 'stable.json', [404, '']);
  assert.equal((await service.check()).status, 'empty');
  rows.set(githubFeed + 'stable.json', [200, envelope(release)]);
  assert.equal((await service.check()).status, 'available');
  assert.deepEqual(hits, [githubFeed + 'stable.json', githubFeed + 'stable.json']);
  const saved = await service.download('0.2.6');
  assert.deepEqual(hits.slice(-2), [installer, cdn]);
  assert.deepEqual(await fs.readFile(saved.file), setup);
  await fs.unlink(saved.file);
  await fs.rmdir(saved.directory);
  rows.set(githubFeed + 'stable.json', [404, '']);
  await assert.rejects(service.check(), { code: 'network' });
});

test('reject a tampered, older or incompatible channel, clear an unconfirmed offer', async t => {
  const { rows, service } = fixture(t);
  await service.check();
  for (const [data, code] of [
    [envelope(release).replace('0.2.6', '0.2.7'), 'signature'],
    [envelope({ ...release, pg_schema: '0029' }), 'incompatible'],
    [envelope({ ...release, version: '0.2.4' }), 'rollback'],
    [envelope({ ...release, expires_at: '2026-12-14T01:00:00Z' }), 'expired'],
  ]) {
    rows.set(githubFeed + 'stable.json', [200, data]);
    await assert.rejects(service.check(), { code });
    await assert.rejects(service.download('0.2.6'), { code: 'manifest' });
  }
});

test('reject other hosts, cleartext, repeated redirects and damaged bytes', async t => {
  const { rows, hits, service } = fixture(t);
  await service.check();
  for (const location of ['https://example.org/x', cdn.replace('https:', 'http:'), cdn.replace('https://', 'https://u@')]) {
    rows.set(installer, [302, '', location]);
    await assert.rejects(service.download('0.2.6'), { code: 'network' });
    assert.equal(hits.at(-1), installer);
  }
  rows.set(installer, [302, '', cdn]);
  rows.set(cdn, [302, '', cdn]);
  await assert.rejects(service.download('0.2.6'), { code: 'network' });
  rows.set(cdn, [200, Buffer.alloc(setup.length)]);
  await assert.rejects(service.download('0.2.6'), { code: 'integrity' });
});
