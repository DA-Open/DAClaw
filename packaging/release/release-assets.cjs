'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const identityFile = 'assets/dara-release.json';
const apiCompat = 'harness-v1';
const semanticVersion = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const sha40 = /^[a-f0-9]{40}$/;
const migrationId = /^[A-Za-z0-9_]{1,32}$/;

function hash(bytes) {
  return crypto.createHash('sha256').update(bytes).digest('hex');
}

function jsonFile(file) {
  return JSON.parse(fs.readFileSync(file, 'utf8'));
}

function writeJson(file, value) {
  fs.writeFileSync(file, JSON.stringify(value, null, 2) + '\n', {flag: 'wx'});
}

function migrationHead(source) {
  const location = path.join(source, 'src/harness/storage/migrations/versions');
  const revisions = new Map();
  for (const name of fs.readdirSync(location).filter(name => name.endsWith('.py') && name !== '__init__.py')) {
    const contents = fs.readFileSync(path.join(location, name), 'utf8');
    const revision = contents.match(/^revision\s*=\s*["']([A-Za-z0-9_]+)["']\s*$/m)?.[1];
    const parent = contents.match(/^down_revision\s*=\s*(?:None|["']([A-Za-z0-9_]+)["'])\s*$/m);
    assert(revision && migrationId.test(revision) && parent && !revisions.has(revision),
      'Expected unique literal Alembic revision and parent declarations.');
    revisions.set(revision, parent[1] ?? null);
  }
  const parents = new Set(revisions.values());
  for (const parent of parents) assert(parent === null || revisions.has(parent), 'Missing Alembic parent.');
  const heads = [...revisions.keys()].filter(revision => !parents.has(revision));
  assert.equal(heads.length, 1, 'A release requires one Alembic head.');
  const visited = new Set();
  for (let current = heads[0]; current !== null; current = revisions.get(current)) {
    assert(!visited.has(current), 'Cyclic Alembic chain.');
    visited.add(current);
  }
  assert.equal(visited.size, revisions.size, 'Disconnected Alembic revisions.');
  return heads[0];
}

function identity(source, version, commit) {
  assert(semanticVersion.test(version) && sha40.test(commit), 'Expected an x.y.z release and full commit SHA.');
  return {version, commit, api_compat: apiCompat, pg_schema: migrationHead(source)};
}

function assetFiles(directory) {
  assert(fs.lstatSync(directory).isDirectory(), 'The Web asset directory must be a regular directory.');
  const files = [];
  function visit(folder, prefix) {
    for (const entry of fs.readdirSync(folder, {withFileTypes: true})) {
      assert(/^[\w-][\w .-]*$/.test(entry.name) && !/\.(?:key|pfx|pem|sqlite3?|duckdb)$/i.test(entry.name),
        'Unexpected entry in the Web assets.');
      const relative = prefix + entry.name;
      const location = path.join(folder, entry.name);
      if (entry.isDirectory()) {
        visit(location, relative + '/');
        continue;
      }
      assert(entry.isFile(), 'Web assets must contain only regular files and directories.');
      const bytes = fs.readFileSync(location);
      files.push({path: relative, bytes: bytes.length, sha256: hash(bytes)});
    }
  }
  visit(directory, '');
  files.sort((a, b) => a.path < b.path ? -1 : a.path > b.path ? 1 : 0);
  assert(files.some(entry => entry.path === 'index.html') &&
    files.some(entry => entry.path.startsWith('assets/') && entry.path.endsWith('.js')),
  'Expected the production personal Web entry and its JavaScript.');
  return files;
}

function assetsManifest(directory, release) {
  const files = assetFiles(directory);
  return {manifest_version: 1, ...release, assets_sha256: hash(JSON.stringify(files)), files};
}

function create(directory, manifestFile, release) {
  writeJson(path.join(directory, identityFile), release);
  writeJson(manifestFile, assetsManifest(directory, release));
}

function artifactIdentity(manifestFile) {
  const {version, commit, api_compat, pg_schema} = jsonFile(manifestFile);
  assert(typeof version === 'string' && semanticVersion.test(version) &&
    typeof commit === 'string' && sha40.test(commit) && api_compat === apiCompat &&
    typeof pg_schema === 'string' && migrationId.test(pg_schema), 'Invalid Web release identity.');
  return {version, commit, api_compat, pg_schema};
}

function verifyAssets(source, manifestFile, release) {
  const declared = jsonFile(manifestFile);
  assert.deepEqual(declared, assetsManifest(source, release), 'Web asset manifest differs from the requested release.');
  assert.deepEqual(jsonFile(path.join(source, identityFile)), release, 'Web asset identity differs from the requested release.');
  return declared;
}

function copyAssets(source, manifestFile, destination, release, recordedManifest) {
  const declared = verifyAssets(source, manifestFile, release);
  fs.mkdirSync(destination);
  for (const entry of declared.files) {
    const sourceFile = path.join(source, entry.path);
    assert(fs.lstatSync(sourceFile).isFile(), 'A validated Web asset changed type.');
    const bytes = fs.readFileSync(sourceFile);
    assert(bytes.length === entry.bytes && hash(bytes) === entry.sha256, 'A validated Web asset changed during staging.');
    const target = path.join(destination, entry.path);
    fs.mkdirSync(path.dirname(target), {recursive: true});
    fs.writeFileSync(target, bytes, {flag: 'wx'});
  }
  if (recordedManifest) writeJson(recordedManifest, declared);
}

function webProxy(source, output) {
  let config = fs.readFileSync(path.join(source, 'docker/harness/nginx.conf'), 'utf8').replace(/\r\n/g, '\n');
  function replace(expected, replacement) {
    assert.equal(config.split(expected).length, 2, 'The legacy ingress layout changed. Review the independent Web ingress.');
    config = config.replace(expected, replacement);
  }
  // The personal UI owns these additional routes. Its native-file endpoints
  // belong to the local device bridge and must never be forwarded by this site.
  const personalRoutes = [
    'GET:/api/harness/auth/feishu/(session|start|callback)',
    'POST:/api/harness/auth/feishu/logout',
    '(GET|POST):/api/harness/auth/feishu/desktop',
    '(GET|POST):/api/harness/me/feishu/bots',
    'DELETE:/api/harness/me/feishu/bots/[a-zA-Z0-9_-]+',
    'POST:/api/harness/me/feishu/bots/[a-zA-Z0-9_-]+/(verify|select|check|resend|disconnect|inbound)',
    '(GET|POST):/api/harness/conversations/[^/]+/feishu-sends',
    'POST:/api/harness/conversations/[^/]+/feishu-sends/[^/]+/(confirm|cancel)',
    'POST:/api/harness/conversations/[^/]+/messages/[^/]+/inputs/[^/]+/preview',
    'GET:/api/harness/conversations/[^/]+/messages/[^/]+/inputs/[^/]+/lineage',
    'GET:/api/harness/runtime/status',
    'GET:/api/harness/tasks/[^/]+(/trace)?',
    'POST:/api/harness/tasks/[^/]+/(cancel|resume|approvals/[^/]+|actions/[^/]+/resolve)',
    'GET:/api/harness/artifacts/[^/]+',
    '(GET|PATCH):/api/harness/data-transforms/[^/]+/registration',
    'POST:/api/harness/data-transforms/[^/]+/register',
    '(GET|POST):/api/harness/memories',
    'GET:/api/harness/memories/[^/]+',
    'POST:/api/harness/memories/[^/]+/(confirm|reject|forget|revise)',
    'GET:/api/harness/subscriptions/watch-candidates',
    'POST:/api/harness/subscriptions',
    'GET:/api/harness/subscriptions/[^/]+/(decisions|silent-digest)',
    'POST:/api/harness/subscriptions/[^/]+/(check|decisions/[^/]+/label)',
    'GET:/api/harness/suggestions',
    'POST:/api/harness/suggestions/[^/]+/(accept|dismiss)',
    'GET:/api/harness/research/leaderboard',
    'POST:/api/harness/research/export',
  ];
  const dialogueMap = 'map "$request_method:$uri" $dialogue_denied {\n    default 0;\n';
  replace(dialogueMap, dialogueMap.replace('default 0;', 'default 1;')
    + personalRoutes.map(route => '    ~^' + route + '$ 0;\n').join(''));
  replace('\nserver {',
    '\nmap "$scheme:$remote_addr" $personal_requires_tls {\n' +
    '    default 0;\n' +
    '    "http:127.0.0.1" 0;\n' +
    '    "http:::1" 0;\n' +
    '    ~^http: 1;\n' +
    '}\n\nserver {');
  replace('    location = / { return 302 /harness.html; }\n    location = /harness.html { try_files $uri =404; }\n',
    '    location = /index.html {\n' +
    '        add_header Cache-Control "no-store" always;\n' +
    '        try_files $uri =404;\n' +
    '    }\n' +
    '    location = /assets/dara-release.json {\n' +
    '        default_type application/json;\n' +
    '        add_header Cache-Control "no-store" always;\n' +
    '        try_files $uri =404;\n' +
    '    }\n' +
    '    location /fonts/ { try_files $uri =404; }\n');
  replace('    root /usr/share/nginx/html;\n',
    '    root /usr/share/nginx/html;\n    if ($personal_requires_tls) { return 403; }\n');
  replace('    location / { return 404; }',
    '    location = /api { return 404; }\n' +
    '    location /api/ { return 404; }\n' +
    '    location / { try_files $uri /index.html; }');
  replace('        proxy_pass http://api:8090/;',
    '        # Use the same host, or change this to an explicitly approved LAN API.\n' +
    '        proxy_pass http://127.0.0.1:8090/;');
  fs.writeFileSync(output, config, {flag: 'wx'});
}

module.exports = {identity, create, artifactIdentity, verifyAssets, copyAssets, webProxy};

if (require.main === module) {
  const [action, source, version, commit, ...args] = process.argv.slice(2);
  const release = identity(source, version, commit);
  if (action === 'create' && args.length === 2) create(...args, release);
  else if (action === 'stage' && (args.length === 3 || args.length === 4)) {
    const [web, manifest, destination, recordedManifest] = args;
    copyAssets(web, manifest, destination, release, recordedManifest);
  }
  else if (action === 'desktop' && args.length === 1) writeJson(args[0], {...release, architecture: 'windows-x64'});
  else if (action === 'web-proxy' && args.length === 1) webProxy(source, args[0]);
  else throw new Error('Expected a release asset command and matching paths.');
}
