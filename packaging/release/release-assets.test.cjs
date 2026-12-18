'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {identity, create, copyAssets, webProxy} = require('./release-assets.cjs');
const {publish, rollback} = require('./publish-web.cjs');

const source = path.resolve(__dirname, '../..');
const commit = 'a'.repeat(40);

function temp(t) {
  const base = fs.realpathSync(os.tmpdir());
  const root = fs.mkdtempSync(path.join(base, 'dara-release-test-'));
  t.after(() => {
    assert.equal(path.dirname(fs.realpathSync(root)), base);
    fs.rmSync(root, {recursive: true});
  });
  return root;
}

test('resolve the single source migration head and reject an added branch', t => {
  const root = temp(t);
  const versions = path.join(root, 'src/harness/storage/migrations/versions');
  fs.mkdirSync(versions, {recursive: true});
  fs.writeFileSync(path.join(versions, '1.py'), 'revision = "first"\ndown_revision = None\n');
  fs.writeFileSync(path.join(versions, '2.py'), 'revision = "second"\ndown_revision = "first"\n');
  const release = identity(root, '0.2.4', commit);
  assert.deepEqual(release, {version: '0.2.4', commit, api_compat: 'harness-v1', pg_schema: 'second'});
  fs.writeFileSync(path.join(versions, '3.py'), 'revision = "third"\ndown_revision = "first"\n');
  assert.throws(() => identity(root, '0.2.4', commit), /one Alembic head/);
});

test('copy exactly the verified assets and refuse extra bytes or a different release', t => {
  const root = temp(t);
  const web = path.join(root, 'web-dist');
  const manifest = path.join(root, 'web-assets.json');
  fs.mkdirSync(path.join(web, 'assets'), {recursive: true});
  fs.writeFileSync(path.join(web, 'index.html'), '<script src="/assets/widget.js"></script>');
  fs.writeFileSync(path.join(web, 'assets/widget.js'), 'globalThis.test = true;');
  const release = identity(source, '0.2.4', commit);
  create(web, manifest, release);
  const data = JSON.parse(fs.readFileSync(manifest, 'utf8'));
  assert.deepEqual(data.files.map(file => file.path), ['assets/dara-release.json', 'assets/widget.js', 'index.html']);
  assert.match(data.assets_sha256, /^[a-f0-9]{64}$/);

  const output = path.join(root, 'staged');
  const recorded = path.join(root, 'staged-manifest.json');
  copyAssets(web, manifest, output, release, recorded);
  assert.deepEqual(fs.readFileSync(recorded), fs.readFileSync(manifest));
  for (const file of data.files) {
    assert.deepEqual(fs.readFileSync(path.join(output, file.path)), fs.readFileSync(path.join(web, file.path)));
  }
  const rejected = path.join(root, 'rejected');
  assert.throws(() => copyAssets(web, manifest, rejected, {...release, version: '0.2.5'}), /manifest differs/);
  fs.writeFileSync(path.join(web, 'assets/widget.js'), 'globalThis.test = true;\n');
  assert.throws(() => copyAssets(web, manifest, rejected, release), /manifest differs/);
  fs.writeFileSync(path.join(web, 'assets/widget.js'), 'globalThis.test = true;');
  fs.writeFileSync(path.join(web, 'alternate.html'), 'extra');
  assert.throws(() => copyAssets(web, manifest, rejected, release), /manifest differs/);
  assert(!fs.existsSync(rejected));
});

test('separate personal Web proxy keeps device routing restrictions and works with a local API', t => {
  const config = path.join(temp(t), 'nginx-personal.conf');
  webProxy(source, config);
  const output = fs.readFileSync(config, 'utf8');
  const baseline = fs.readFileSync(path.join(source, 'docker/harness/nginx.conf'), 'utf8').replace(/\r\n/g, '\n');
  const preamble = baseline.split('\nserver {')[0];
  for (const unchanged of preamble.split('\n').filter(line => line.trim() !== 'default 0;')) {
    assert(output.split('\n').includes(unchanged));
  }
  assert(output.includes('$dialogue_denied {\n    default 1;'));
  assert(output.includes('$device_requires_tls {\n    default 0;'));
  assert(output.includes('location / { try_files $uri /index.html; }'));
  assert(output.includes('location /api/ { return 404; }'));
  assert(output.includes('proxy_pass http://127.0.0.1:8090/;'));
  assert(output.includes('if ($personal_requires_tls) { return 403; }'));
  assert(output.includes('location = /assets/dara-release.json'));
  assert.match(output, /location = \/index\.html \{\n\s+add_header Cache-Control "no-store" always;/);
  assert.match(output, /location = \/assets\/dara-release\.json \{\n\s+default_type application\/json;\n\s+add_header Cache-Control "no-store" always;/);
  assert(output.includes('~^(GET|POST):/api/harness/conversations/[^/]+/feishu-sends$ 0;'));
  assert(output.includes('~^POST:/api/harness/conversations/[^/]+/messages/[^/]+/inputs/[^/]+/preview$ 0;'));
  assert(output.includes('~^GET:/api/harness/conversations/[^/]+/messages/[^/]+/inputs/[^/]+/lineage$ 0;'));
  assert(output.includes('~^(GET|PATCH):/api/harness/data-transforms/[^/]+/registration$ 0;'));
  assert(output.includes('~^POST:/api/harness/data-transforms/[^/]+/register$ 0;'));
  assert(output.includes('~^GET:/api/harness/research/evaluations/workbench$ 0;'));
  assert(!output.includes('POST:/api/harness/research/evaluations/'));
  assert(output.includes('~^GET:/api/harness/research/evaluations/catalog$ 0;'));
  assert(output.includes('~^GET:/api/harness/research/evaluations/runs$ 0;'));
  assert(output.includes('~^GET:/api/harness/research/evaluations/runs/eval_[a-f0-9]+$ 0;'));
  assert(!output.includes('~^(GET|POST):/api/harness/research/evaluations/runs$ 0;'));
  assert(output.includes('~^GET:/api/harness/research/evaluations/formal/catalog$ 0;'));
  assert(output.includes('~^GET:/api/harness/research/evaluations/formal/runs$ 0;'));
  assert(output.includes('~^GET:/api/harness/research/evaluations/formal/runs/eval_[a-f0-9]+$ 0;'));
  assert(!output.includes('~^(GET|POST):/api/harness/research/evaluations/formal/runs$ 0;'));
  assert(!output.includes('/feishu/webhook'));
  assert(!output.includes('/local-folder/discovery'));
  assert(!output.includes('location = /api/harness/version'));
  assert(output.includes('if ($dialogue_denied) { return 404; }'));
  assert(output.includes('if ($device_requires_tls) { return 401; }'));
  assert(!output.includes('return 302 /harness.html'));
});

test('publish and roll back local Web releases without changing their immutable assets', t => {
  const root = temp(t);
  function artifact(version) {
    const directory = path.join(root, version);
    const assets = path.join(directory, 'web-dist');
    fs.mkdirSync(path.join(assets, 'assets'), {recursive: true});
    fs.writeFileSync(path.join(assets, 'index.html'), '<p>' + version + '</p>');
    fs.writeFileSync(path.join(assets, 'assets/main.js'), '{}');
    create(assets, path.join(directory, 'web-assets.json'), identity(source, version, commit));
    return directory;
  }
  const older = artifact('0.2.4');
  const newer = artifact('0.2.5');
  const target = path.join(root, 'published');
  const first = publish(older, target, '/srv/lab-web');
  const second = publish(newer, target);
  assert.equal(second.previous, first.active);
  assert.equal(publish(newer, target).previous, first.active);
  const config = path.join(target, 'current-nginx.conf');
  assert(fs.readFileSync(config, 'utf8').includes('root "' + second.web_root + '";'));
  assert.equal(rollback(target).active, first.active);
  assert(fs.readFileSync(config, 'utf8').includes('root "' + first.web_root + '";'));
  const secondIndex = path.join(target, 'releases', second.active, 'web-dist/index.html');
  assert.equal(fs.readFileSync(secondIndex, 'utf8'), '<p>0.2.5</p>');
  fs.writeFileSync(secondIndex, 'changed');
  const selected = fs.readFileSync(config, 'utf8');
  assert.throws(() => rollback(target), /manifest differs/);
  assert.equal(fs.readFileSync(config, 'utf8'), selected);
  assert.throws(() => publish(older, root), /empty directory/);
});
