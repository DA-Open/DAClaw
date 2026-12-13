'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {randomUUID} = require('node:crypto');
const {artifactIdentity, verifyAssets, copyAssets, webProxy} = require('./release-assets.cjs');

const repo = path.resolve(__dirname, '../..');
const releaseId = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)-[a-f0-9]{40}$/;
const marker = 'daraos-personal-web-v1\n';
const header = '# DaraOS Web selection ';

function publishRename(source, destination) {
  for (let attempt = 0; ; attempt++) {
    try {
      fs.renameSync(source, destination);
      return;
    } catch (error) {
      if (process.platform !== 'win32' || attempt === 5 || !['EPERM', 'EACCES', 'EBUSY'].includes(error.code)) throw error;
      // A Windows scanner can hold a just-written file briefly. Keep its old
      // selection until the native rename actually succeeds.
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 50 * (attempt + 1));
    }
  }
}

function servingPath(value) {
  const normalized = value.replaceAll('\\', '/').replace(/\/$/, '');
  assert(/^(?:[A-Za-z]:)?\/[^/]/.test(normalized) &&
    !/[\x00-\x1f"'$#;{}]/.test(normalized) &&
    !normalized.split('/').some(part => part === '..' || part === '.'),
  'Use a safe absolute path for the Nginx mount root.');
  return normalized;
}

function releaseHasAssets(location) {
  assert(fs.lstatSync(location).isDirectory(), 'Expected an immutable Web release directory.');
  const manifest = path.join(location, 'web-assets.json');
  const identity = artifactIdentity(manifest);
  assert.equal(path.basename(location), identity.version + '-' + identity.commit, 'Release identity does not match its directory.');
  return verifyAssets(path.join(location, 'web-dist'), manifest, identity);
}

function selection(config) {
  if (!fs.existsSync(config)) return null;
  assert(fs.lstatSync(config).isFile(), 'The active site configuration must be a regular file.');
  const line = fs.readFileSync(config, 'utf8').split('\n', 1)[0];
  assert(line.startsWith(header), 'Refusing to replace an unrecognized site configuration.');
  const selected = JSON.parse(line.slice(header.length));
  assert(releaseId.test(selected.active) && (selected.previous === null || releaseId.test(selected.previous)),
    'Invalid active or previous Web release.');
  assert.equal(servingPath(selected.serving_directory), selected.serving_directory);
  return selected;
}

function select(root, releases, selected) {
  const release = path.join(releases, selected.active);
  releaseHasAssets(release);
  const template = fs.readFileSync(path.join(release, 'nginx-personal.conf'), 'utf8');
  const original = '    root /usr/share/nginx/html;';
  assert.equal(template.split(original).length, 2, 'Expected one Web document root.');
  const webRoot = selected.serving_directory + '/releases/' + selected.active + '/web-dist';
  const config = header + JSON.stringify(selected) + '\n' +
    template.replace(original, '    root "' + webRoot + '";');
  const temporary = path.join(root, '.nginx-' + randomUUID());
  fs.writeFileSync(temporary, config, {flag: 'wx'});
  try {
    publishRename(temporary, path.join(root, 'current-nginx.conf'));
  } finally {
    if (fs.existsSync(temporary)) fs.unlinkSync(temporary);
  }
  return {...selected, web_root: webRoot};
}

function stageRelease(releases, id, artifact, release, incoming) {
  const destination = path.join(releases, id);
  if (fs.existsSync(destination)) {
    assert.deepEqual(releaseHasAssets(destination), incoming, 'This release directory already contains different assets.');
    return;
  }
  const staged = fs.mkdtempSync(path.join(releases, '.stage-'));
  try {
    copyAssets(path.join(artifact, 'web-dist'), path.join(artifact, 'web-assets.json'),
      path.join(staged, 'web-dist'), release, path.join(staged, 'web-assets.json'));
    // Use this operator's trusted checkout for the server template.
    webProxy(repo, path.join(staged, 'nginx-personal.conf'));
    publishRename(staged, destination);
  } finally {
    if (fs.existsSync(staged)) {
      assert.equal(path.dirname(fs.realpathSync(staged)), fs.realpathSync(releases), 'Unsafe stage cleanup.');
      fs.rmSync(staged, {recursive: true});
    }
  }
}

function withPublication(directory, initialize, perform) {
  const root = path.resolve(directory);
  if (initialize && !fs.existsSync(root)) fs.mkdirSync(root);
  assert(fs.lstatSync(root).isDirectory(), 'Use a dedicated Web publication directory.');
  const owner = path.join(root, 'dara-web-publish');
  if (initialize && !fs.existsSync(owner)) {
    assert.equal(fs.readdirSync(root).length, 0, 'Use an empty directory for first Web publication.');
    fs.writeFileSync(owner, marker, {flag: 'wx'});
  }
  assert(fs.lstatSync(owner).isFile() && fs.readFileSync(owner, 'utf8') === marker,
    'Not a DaraOS Web publication directory.');
  const lock = path.join(root, '.publish-lock');
  const guard = fs.openSync(lock, 'wx');
  try {
    const releases = path.join(root, 'releases');
    if (initialize && !fs.existsSync(releases)) fs.mkdirSync(releases);
    assert(fs.lstatSync(releases).isDirectory(), 'Expected a regular release directory.');
    return perform(root, releases, selection(path.join(root, 'current-nginx.conf')));
  } finally {
    fs.closeSync(guard);
    fs.unlinkSync(lock);
  }
}

function publish(artifact, directory, servingDirectory) {
  const manifest = path.join(artifact, 'web-assets.json');
  const release = artifactIdentity(manifest);
  const incoming = verifyAssets(path.join(artifact, 'web-dist'), manifest, release);
  const id = release.version + '-' + release.commit;
  return withPublication(directory, true, (root, releases, current) => {
    const serve = servingPath(servingDirectory ?? current?.serving_directory ?? root);
    assert(!current || serve === current.serving_directory, 'Use a new publication directory to change the site mount root.');
    stageRelease(releases, id, artifact, release, incoming);
    const previous = current?.active === id ? current.previous : current?.active ?? null;
    return select(root, releases, {active: id, previous, serving_directory: serve});
  });
}

function rollback(directory) {
  return withPublication(directory, false, (root, releases, current) => {
    assert(current?.previous, 'No previous Web release is available.');
    return select(root, releases, {
      active: current.previous, previous: current.active, serving_directory: current.serving_directory,
    });
  });
}

module.exports = {publish, rollback};

if (require.main === module) {
  const [operation, ...args] = process.argv.slice(2);
  if (operation === 'publish' && (args.length === 2 || args.length === 3)) console.log(JSON.stringify(publish(...args), null, 2));
  else if (operation === 'rollback' && args.length === 1) console.log(JSON.stringify(rollback(...args), null, 2));
  else throw new Error('Use publish <artifact-directory> <new-site-directory> [Nginx-mount-path] or rollback <site-directory>.');
}
