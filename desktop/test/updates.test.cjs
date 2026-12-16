'use strict';

const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { createHash, generateKeyPairSync, sign } = require('node:crypto');
const { EventEmitter, once } = require('node:events');
const fs = require('node:fs/promises');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const readline = require('node:readline');
const test = require('node:test');
const { setTimeout: delay } = require('node:timers/promises');
const vm = require('node:vm');
const { createUpdater, loadUpdateSettings, releasePin, updateTrustFile, UpdateError } = require('../updates.cjs');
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

test('checks are passive until explicit install, and busy requests do not overlap', async () => {
  const effects = [];
  const state = [];
  let result = 'available';
  let checkAvailable, finishDownload;
  const ui = createUpdateUi({
    initial: { status: 'configured', currentVersion: build.version },
    updater: {
      async check() {
        effects.push('check');
        await new Promise(resolve => { checkAvailable = resolve; });
        return { status: result, version: nextVersion, notes: 'fixture' };
      },
      async download(version) {
        effects.push('download ' + version);
        await new Promise(resolve => { finishDownload = resolve; });
        return { version };
      },
    },
    async startInstaller(file) { effects.push('install ' + file.version); },
    onState(value) { state.push(value.status); },
  });
  assert.deepEqual(effects, []);
  assert.equal((await ui.install()).status, 'configured');
  const first = ui.check();
  assert.equal((await ui.check()).status, 'checking');
  assert.equal((await ui.install()).status, 'checking');
  checkAvailable();
  assert.deepEqual(await first, {
    status: 'available', currentVersion: build.version, version: nextVersion, notes: 'fixture',
  });
  assert.equal(ui.dismiss().status, 'deferred');
  assert.equal((await ui.install()).status, 'deferred');
  assert.deepEqual(effects, ['check']);

  const empty = ui.check();
  result = 'empty';
  checkAvailable();
  assert.deepEqual(await empty, { status: 'empty', currentVersion: build.version });

  const again = ui.check();
  result = 'available';
  checkAvailable();
  await again;
  const installing = ui.install();
  assert.equal((await ui.install()).status, 'downloading');
  assert.equal((await ui.check()).status, 'downloading');
  finishDownload();
  assert.equal((await installing).status, 'installing');
  assert.deepEqual(effects, ['check', 'check', 'check', 'download ' + nextVersion, 'install ' + nextVersion]);
  assert.deepEqual(state, ['checking', 'available', 'deferred', 'checking', 'empty',
    'checking', 'available', 'downloading', 'installing']);
});

test('a download failure clears the offer and can be checked again', async () => {
  let checks = 0;
  const ui = createUpdateUi({
    initial: { status: 'configured', currentVersion: build.version },
    updater: {
      async check() { checks++; return { status: 'available', version: nextVersion }; },
      async download() { throw new UpdateError('integrity'); },
    },
    startInstaller() { assert.fail('a damaged download must never start the installer'); },
    onState() {},
  });
  await ui.check();
  assert.deepEqual(await ui.install(), { status: 'integrity', currentVersion: build.version });
  assert.equal((await ui.install()).status, 'integrity');
  assert.equal((await ui.check()).status, 'available');
  assert.equal(checks, 2);
});

test('only a trusted app-window main frame can explicitly check after startup', async () => {
  const origin = 'http://127.0.0.1:45123';
  const effects = [];
  const app = Object.assign(new EventEmitter(), {
    getVersion: () => build.version,
    isPackaged: true,
    setPath() {},
    requestSingleInstanceLock: () => true,
    whenReady: async () => {},
    setAppUserModelId() {},
    quit() {},
  });
  let window;
  class Window extends EventEmitter {
    constructor() {
      super();
      this.webContents = Object.assign(new EventEmitter(), {
        getURL: () => this.url ?? 'about:blank', mainFrame: {}, setWindowOpenHandler() {}, send() {},
      });
      window = this;
    }
    static getAllWindows() { return [window]; }
    static fromWebContents(contents) { return contents === window.webContents ? window : undefined; }
    isDestroyed() { return false; }
    isMinimized() { return false; }
    isVisible() { return this.visible === true; }
    show() { this.visible = true; effects.push('shown'); }
    focus() {}
    async loadURL(url) { this.url = this.webContents.mainFrame.url = url; }
  }
  const handlers = new Map();
  let bridgeCallbacks, install;
  const fake = {
    electron: {
      app, BrowserWindow: Window, ipcMain: { handle(name, handler) { handlers.set(name, handler); }, on() {} },
      Menu: { buildFromTemplate: value => value, setApplicationMenu() {} },
      session: { defaultSession: {
        setPermissionCheckHandler() {}, setPermissionRequestHandler() {}, webRequest: { onBeforeRequest() {} },
      } },
    },
    './local-runtime.cjs': {
      desktopLaunch: () => ({ invocation: {}, config: { userData: 'fixture', managedLocal: false } }),
    },
    './bridge.cjs': { startBridge(callbackConfig, callbacks) {
      bridgeCallbacks = callbacks;
      return { async stop() { effects.push('stopped bridge'); return true; } };
    } },
    './credentials.cjs': { credentialStore: () => ({}), rememberBinding: () => false },
    './updates.cjs': {
      createUpdater() {}, loadUpdateSettings: () => ({ status: 'configured', currentVersion: build.version }),
      UpdateError: class extends Error {},
    },
    './update-ui.cjs': {
      createUpdateUi({ startInstaller }) {
        install = startInstaller;
        return {
          status: () => 'snapshot', check: async () => { effects.push('manual'); },
          install: async () => { effects.push('install'); },
        };
      },
    },
    './update-windows.cjs': {
      async prepareInstaller() { effects.push('prepared'); return { abort() {}, async arm() {} }; },
    },
    './contract.cjs': require('../contract.cjs'),
    './evaluation-folder.cjs': require('../evaluation-folder.cjs'),
  };
  const source = await fs.readFile(path.join(__dirname, '..', 'main.cjs'), 'utf8');
  const run = vm.runInNewContext('(function(require, __dirname) {\n' + source + '\n})', { process, console });
  run(module => Object.hasOwn(fake, module) ? fake[module] : require(module), path.dirname(__dirname));
  await new Promise(resolve => setImmediate(resolve));
  const trusted = { sender: window.webContents, senderFrame: window.webContents.mainFrame };
  const check = handlers.get('dara:update-check');
  assert.throws(() => check(trusted), { message: 'handoff' });
  await assert.rejects(install({}), { message: 'handoff' });
  assert.deepEqual(effects, []);

  bridgeCallbacks.onClose('services');
  window.emit('ready-to-show');
  window.webContents.emit('did-finish-load');
  assert.throws(() => check(trusted), { message: 'handoff' });
  assert.deepEqual(effects, ['shown']);
  assert.match(window.url, /^data:text/);
  const retry = { url: 'dara-desktop-action://retry/', preventDefault() {}, isMainFrame: true };
  window.webContents.emit('will-frame-navigate', retry);
  bridgeCallbacks.onReady(origin);
  assert.throws(() => check(trusted), { message: 'handoff' });
  assert.deepEqual(effects, ['shown']);
  window.webContents.emit('did-finish-load');
  window.webContents.emit('did-finish-load');
  assert.deepEqual(effects, ['shown']);
  assert.equal(handlers.get('dara:update-status')(trusted), 'snapshot');
  const child = { ...trusted, senderFrame: { url: origin } };
  const untrusted = { mainFrame: { url: origin } };
  assert.throws(() => check(child), { message: 'handoff' });
  assert.throws(() => check({ sender: untrusted, senderFrame: untrusted.mainFrame }), { message: 'handoff' });
  assert.throws(() => handlers.get('dara:update-install')(trusted, 'renderer-input'), { message: 'handoff' });
  await check(trusted);
  await handlers.get('dara:update-install')(trusted);
  assert.deepEqual(effects, ['shown', 'manual', 'install']);
});

test('Windows PowerShell preserves the separate arguments of the installed desktop on restart', {
  skip: process.platform !== 'win32',
}, async () => {
  const filename = path.join(__dirname, '..', 'update-handoff.ps1');
  const script = await fs.readFile(filename, 'utf8');
  const definitions = script.slice(0, script.indexOf('function Assert-PrivateStage'));
  const argumentsJson = JSON.stringify(['--local-data', 'C:\\Trial Space\\data', '--hidden']);
  const commands = definitions + '\n'
    + "Restart-Arguments '[]' | ForEach-Object { [Console]::WriteLine('[' + $_ + ']') }\n"
    + `[Console]::WriteLine((Restart-Arguments '${argumentsJson}'))\n`;
  const powershell = path.join(process.env.SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
  const child = spawn(powershell, ['-NoProfile', '-NonInteractive', '-EncodedCommand',
    Buffer.from(commands, 'utf16le').toString('base64')], { windowsHide: true });
  let stdout = '';
  let stderr = '';
  child.stdout.setEncoding('utf8').on('data', chunk => { stdout += chunk; });
  child.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk; });
  assert.deepEqual(await once(child, 'close'), [0, null], stderr);
  assert.equal(stdout.trim().replace(/\r\n/g, '\n'), '[]\n"--local-data" "C:\\Trial Space\\data" "--hidden"');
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

test('Windows handoff waits for sibling images and open handles and reclaims a cancelled installer', {
  skip: process.platform !== 'win32', timeout: 30_000,
}, async t => {
  const root = await testFolder(t);
  const appPath = path.join(root, 'DaraFixture.exe');
  await fs.copyFile(process.execPath, appPath);
  async function startOldApp() {
    const child = spawn(appPath, ['-e', "console.log('ready'); process.stdin.resume()"], { windowsHide: true });
    const lines = readline.createInterface({ input: child.stdout });
    t.after(() => child.kill());
    assert.equal((await once(lines, 'line'))[0], 'ready');
    return child;
  }
  const parent = await startOldApp();
  const sibling = await startOldApp();
  const directory = await makeUpdateStage(root);
  const file = path.join(directory, assetName);
  const system = path.join(process.env.SystemRoot, 'System32');
  const fakeInstaller = path.join(system, 'where.exe');
  // With no arguments the standard system executable returns nonzero promptly,
  // exercising the same cleanup path as Cancel without an interactive installer.
  const bytes = await fs.readFile(fakeInstaller);
  await fs.writeFile(file, bytes);
  const script = await fs.readFile(path.join(__dirname, '..', 'update-handoff.ps1'), 'utf8');
  const helper = spawn(path.join(system, 'WindowsPowerShell', 'v1.0', 'powershell.exe'),
    ['-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', Buffer.from(script, 'utf16le').toString('base64')], {
      windowsHide: true,
      env: {
        ...process.env,
        DARA_UPDATE_OPERATION: 'handoff', DARA_UPDATE_STAGE: directory, DARA_UPDATE_FILE: file,
        DARA_UPDATE_BYTES: String(bytes.length), DARA_UPDATE_EXPIRES: String(Date.now() + 25_000),
        DARA_UPDATE_SHA256: sha(bytes), DARA_UPDATE_APP: appPath, DARA_UPDATE_PID: String(parent.pid),
      },
    });
  const lines = readline.createInterface({ input: helper.stdout });
  const exited = once(helper, 'close');
  t.after(() => helper.kill());
  assert.equal((await Promise.race([once(lines, 'line'), exited]))[0], 'READY');
  const armed = once(lines, 'line');
  helper.stdin.end('GO\n');
  assert.equal((await Promise.race([armed, exited]))[0], 'ARMED');

  const releaseParent = once(parent, 'close');
  parent.stdin.end();
  await releaseParent;
  await new Promise(resolve => setTimeout(resolve, 400));
  assert.equal(helper.exitCode, null);
  await fs.access(file);

  const extraHandle = await fs.open(appPath, 'r');
  try {
    const releaseSibling = once(sibling, 'close');
    sibling.stdin.end();
    await releaseSibling;
    await new Promise(resolve => setTimeout(resolve, 400));
    assert.equal(helper.exitCode, null);
    await fs.access(file);
  } finally {
    await extraHandle.close();
  }
  assert.equal((await exited)[0], 0);
  await assert.rejects(fs.access(directory), { code: 'ENOENT' });
});

test('Windows handoff launches and reclaims a verified fixture after the owning process exits', {
  skip: process.platform !== 'win32', timeout: 25_000,
}, async t => {
  const root = await testFolder(t);
  const appPath = path.join(root, 'DaraHandoffOwner.exe');
  await fs.copyFile(process.execPath, appPath);
  const directory = await makeUpdateStage(root);
  const file = path.join(directory, assetName);
  const bytes = await fs.readFile(path.join(process.env.SystemRoot, 'System32', 'where.exe'));
  await fs.writeFile(file, bytes);
  const download = { directory, file, digest: sha(bytes), size: bytes.length, expires: Date.now() + 20_000 };
  const code = `
    const { prepareInstaller } = require(process.argv[1]);
    prepareInstaller(JSON.parse(process.argv[2])).then(async handoff => {
      await handoff.arm();
      process.stdout.write('armed\\n');
    }).catch(error => { console.error(error); process.exitCode = 1; });
  `;
  const parent = spawn(appPath, ['-e', code, require.resolve('../update-windows.cjs'), JSON.stringify(download)], {
    detached: true, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'],
  });
  t.after(() => parent.kill());
  let stdout = '';
  let stderr = '';
  parent.stdout.setEncoding('utf8').on('data', chunk => { stdout += chunk; });
  parent.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk; });
  assert.deepEqual(await once(parent, 'close'), [0, null], stderr);
  assert.equal(stdout.trim(), 'armed');

  const deadline = Date.now() + 8_000;
  while (Date.now() < deadline) {
    try {
      await fs.access(directory);
    } catch (error) {
      if (error.code === 'ENOENT') return;
      throw error;
    }
    await delay(100);
  }
  await assert.rejects(fs.access(directory), { code: 'ENOENT' },
    'the updater worker must outlive the exited app to launch and reclaim the fixture');
});
