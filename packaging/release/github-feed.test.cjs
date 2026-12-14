'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { generateKeyPairSync, sign } = require('node:crypto');
const { checkPrevious } = require('./github-feed.cjs');

test('channel renewal permits the same bytes or a newer version only', () => {
  const { privateKey, publicKey } = generateKeyPairSync('ed25519');
  const build = { version: '0.2.9', commit: 'a'.repeat(40), pg_schema: '0028',
    asset: { sha256: 'a'.repeat(64) }, expires_at: '2026-12-19T00:00:00Z' };
  const manifest = JSON.stringify(build);
  const previous = { manifest, signature: sign(null, Buffer.from(manifest), privateKey).toString('base64') };
  checkPrevious(previous, { ...build, expires_at: '2027-01-01T00:00:00Z' }, publicKey);
  checkPrevious(previous, { ...build, version: '0.2.10' }, publicKey);
  for (const invalid of [{ version: '0.2.8' }, { pg_schema: '0029' }, { asset: {} },
    { commit: 'b'.repeat(40) }, { expires_at: '2026-12-18T00:00:00Z' }]) {
    assert.throws(() => checkPrevious(previous, { ...build, ...invalid }, publicKey));
  }
  assert.throws(() => checkPrevious({ ...previous, manifest: manifest + ' ' }, build, publicKey));
});
