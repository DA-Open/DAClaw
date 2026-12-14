'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const { createHash, verify } = require('node:crypto');
const path = require('node:path');
const { githubFeed, updateTrustFile } = require('../../desktop/updates.cjs');
const { signRelease } = require('./sign-update.cjs');

function sha(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

function checkPrevious(previous, next, publicKey) {
  assert(verify(null, Buffer.from(previous.manifest), publicKey, Buffer.from(previous.signature, 'base64')),
    'The published channel did not match the release key.');
  const last = JSON.parse(previous.manifest);
  const parts = next.version.split('.').map(Number);
  const prior = last.version.split('.').map(Number);
  const order = parts.map((n, i) => n - prior[i]).find(Boolean);
  if (order) assert(order > 0, 'Refusing to publish a lower version.');
  else {
    for (const key of ['version', 'commit', 'architecture', 'api_compat', 'pg_schema', 'asset']) {
      assert.deepEqual(last[key], next[key], 'A renewal must keep the published build and installer.');
    }
    assert(Date.parse(next.expires_at) >= Date.parse(last.expires_at), 'Refusing to shorten the validity window.');
  }
}

async function prepare(release, key, output, notesFile, previousFile) {
  const config = updateTrustFile(path.join(__dirname, 'github-update.json'));
  assert.equal(config.feed_url, githubFeed);
  const metadata = JSON.parse((await fs.readFile(path.join(release, 'release-artifacts.json'), 'utf8')).replace(/^\uFEFF/, ''));
  assert.equal(metadata.windows.update_config_sha256, sha(JSON.stringify(config, null, 2) + '\n'),
    'This installer was not packaged for the production channel.');
  const web = await fs.readFile(path.join(release, 'DaraOS-Web.zip'));
  assert.equal(metadata.web.file, 'DaraOS-Web.zip');
  assert.equal(metadata.web.bytes, web.length);
  assert.equal(metadata.web.sha256, sha(web));
  const next = await signRelease(release, key, output, { hours: 720, notesFile });
  const manifest = await fs.readFile(path.join(output, 'release-manifest.json'), 'utf8');
  const signature = (await fs.readFile(path.join(output, 'release-manifest.sig'), 'utf8')).trim();
  assert(verify(null, Buffer.from(manifest), config.public_key, Buffer.from(signature, 'base64')),
    'Signing key does not correspond to the installed public key.');
  if (previousFile) checkPrevious(JSON.parse(await fs.readFile(previousFile, 'utf8')), next, config.public_key);
  await fs.writeFile(path.join(output, 'stable.json'), JSON.stringify({ manifest, signature }) + '\n', { flag: 'wx' });
  return next;
}

if (require.main === module) {
  const [release, key, output, notes, previous] = process.argv.slice(2);
  prepare(release, key, output, notes || undefined, previous).then(next => {
    console.log('Signed DaraOS ' + next.version + ' (' + next.commit + ') through ' + next.expires_at);
  }).catch(error => {
    console.error(error.message);
    process.exitCode = 1;
  });
}

module.exports = { checkPrevious };
