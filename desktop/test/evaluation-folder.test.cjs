'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');
const helper = require('../evaluation-folder.cjs');

const address = 'http://127.0.0.1:49323';
const token = 'a'.repeat(64);
const syntheticPath = path.resolve('合成项目', '数据');
const receipt = { ref: 'dir_' + 'a'.repeat(32), label: '数据' };
const denied = { message: '无法选择评测目录。' };

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

async function mainFixture({ managed = true, file = null, hidden = false } = {}) {
  const dialogs = [];
  const requests = [];
  const handlers = new Map();
  const app = Object.assign(new EventEmitter(), {
    getVersion: () => '0.0.1', isPackaged: true, setPath() {},
    requestSingleInstanceLock: () => true, whenReady: async () => {}, setAppUserModelId() {}, quit() {},
  });
  const fixture = {
    choose: async () => ({ canceled: false, filePaths: [syntheticPath] }),
    register: async () => receipt,
    dialogs, requests,
  };
  let mainWindow;
  class Window extends EventEmitter {
    constructor() {
      super();
      this.visible = false;
      this.focused = false;
      this.webContents = Object.assign(new EventEmitter(), {
        mainFrame: { url: 'about:blank' }, getURL() { return this.mainFrame.url; },
        isLoadingMainFrame: () => Boolean(this.loading), setWindowOpenHandler() {},
      });
      mainWindow = this;
    }
    static fromWebContents() { return mainWindow; }
    static getAllWindows() { return [mainWindow]; }
    isDestroyed() { return Boolean(this.destroyed); }
    isVisible() { return this.visible; }
    isFocused() { return this.focused; }
    isMinimized() { return false; }
    show() { this.visible = true; }
    focus() { this.focused = true; }
    async loadURL(url) { this.webContents.mainFrame.url = url; }
  }
  const imports = {
    electron: {
      app, BrowserWindow: Window,
      dialog: { showOpenDialog(parent, options) {
        dialogs.push({ parent, options });
        return fixture.choose();
      } },
      ipcMain: { handle(name, handler) { handlers.set(name, handler); }, on() {} },
      Menu: { buildFromTemplate: value => value, setApplicationMenu() {} },
      session: { defaultSession: {
        setPermissionCheckHandler() {}, setPermissionRequestHandler() {},
        webRequest: { onBeforeRequest() {}, onBeforeSendHeaders() {}, onCompleted() {} },
      } },
    },
    './local-runtime.cjs': {
      desktopLaunch: () => ({ invocation: { file }, config: { managedLocal: managed, hidden, userData: 'fixture' } }),
    },
    './evaluation-folder.cjs': {
      ...helper,
      registerEvaluationFolder(...values) {
        requests.push(values);
        return fixture.register();
      },
    },
    './bridge.cjs': { startBridge(_config, callbacks) {
      fixture.onReady = callbacks.onReady;
      fixture.onClose = callbacks.onClose;
      return { stop: async () => true };
    } },
    './credentials.cjs': { credentialStore: () => ({}), rememberBinding: () => false },
    './updates.cjs': { loadUpdateSettings: () => ({}), createUpdater() {}, UpdateError: Error },
    './update-ui.cjs': { createUpdateUi: () => ({}) },
    './update-windows.cjs': {},
    './contract.cjs': require('../contract.cjs'),
  };
  const source = fs.readFileSync(path.join(__dirname, '..', 'main.cjs'), 'utf8');
  const run = vm.runInNewContext('(function(require, __dirname) {\n' + source + '\n})', {
    process: { argv: [], env: {}, platform: 'win32' }, console,
  });
  run(module => imports[module] ?? require(module), path.dirname(__dirname));
  await new Promise(resolve => setImmediate(resolve));
  fixture.window = mainWindow;
  fixture.contents = mainWindow.webContents;
  fixture.trusted = { sender: fixture.contents, senderFrame: fixture.contents.mainFrame };
  fixture.pick = handlers.get('dara:pick-evaluation-folder');
  fixture.ready = () => {
    fixture.onReady(address, token);
    mainWindow.emit('ready-to-show');
    fixture.contents.emit('did-finish-load');
  };
  return fixture;
}

test('evaluation IPC requires a ready, interactive managed main window and exact arguments', async () => {
  const f = await mainFixture();
  await assert.rejects(f.pick(f.trusted, 'dataset'), denied);
  f.ready();
  const frame = { url: f.trusted.senderFrame.url };
  const popup = { mainFrame: frame };
  for (const args of [
    [{ sender: f.contents, senderFrame: frame }, 'dataset'],
    [{ sender: popup, senderFrame: frame }, 'output'],
    [f.trusted, 'output', syntheticPath],
    [f.trusted, { purpose: 'dataset', path: syntheticPath }],
    [f.trusted, 'external'],
  ]) await assert.rejects(f.pick(...args), denied);
  f.contents.mainFrame.url = 'https://example.invalid/research';
  await assert.rejects(f.pick(f.trusted, 'dataset'), denied);
  f.contents.mainFrame.url = address + '/research';
  f.window.focused = false;
  await assert.rejects(f.pick(f.trusted, 'dataset'), denied);
  f.window.focused = true;
  f.contents.emit('did-finish-load');
  assert.equal(f.dialogs.length, 0);

  for (const purpose of ['dataset', 'output', 'download']) {
    assert.deepEqual(await f.pick(f.trusted, purpose), receipt);
    const current = f.dialogs.at(-1);
    assert.equal(current.parent, f.window);
    assert.equal(current.options.title, helper.evaluationFolderTitle(purpose));
    assert.deepEqual(Array.from(current.options.properties), ['openDirectory']);
    assert.deepEqual(f.requests.at(-1), [address, token, purpose, syntheticPath]);
  }

  for (const options of [{ managed: false }, { file: 'externally-managed.json' }, { hidden: true }]) {
    const inaccessible = await mainFixture(options);
    inaccessible.ready();
    await assert.rejects(inaccessible.pick(inaccessible.trusted, 'dataset'), denied);
    assert.equal(inaccessible.dialogs.length, 0);
  }
});

test('cancel is null, while a stale navigation, changed bridge or failed dialog is a fixed rejection', async () => {
  const f = await mainFixture();
  f.ready();
  const choose = deferred();
  f.choose = () => choose.promise;
  const pending = f.pick(f.trusted, 'dataset');
  await assert.rejects(f.pick(f.trusted, 'output'), denied);
  choose.resolve({ canceled: true, filePaths: [] });
  assert.equal(await pending, null);
  assert.equal(f.requests.length, 0);

  const navigation = deferred();
  f.choose = () => navigation.promise;
  const stale = f.pick(f.trusted, 'dataset');
  f.contents.emit('did-start-navigation', {}, address + '/research', false, true);
  f.contents.emit('did-start-navigation', { isMainFrame: true });
  navigation.resolve({ canceled: false, filePaths: [syntheticPath] });
  await assert.rejects(stale, denied);
  assert.equal(f.requests.length, 0);

  f.choose = async () => { throw new Error(syntheticPath); };
  await assert.rejects(f.pick(f.trusted, 'dataset'), denied);
  f.choose = async () => ({ canceled: false, filePaths: [syntheticPath] });
  const returned = deferred();
  const entered = deferred();
  f.register = () => { entered.resolve(); return returned.promise; };
  const disconnected = f.pick(f.trusted, 'download');
  await entered.promise;
  f.onClose('services');
  returned.resolve(receipt);
  await assert.rejects(disconnected, denied);
});

test('top-frame preload only exposes the typed action and maps invocation errors', async () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'preload.cjs'), 'utf8');
  const invokeArgs = [];
  let exposed;
  let shouldFail = false;
  const imports = {
    electron: {
      contextBridge: { exposeInMainWorld(name, value) { assert.equal(name, 'daraDesktop'); exposed = value; } },
      ipcRenderer: { async invoke(...args) {
        invokeArgs.push(args);
        if (shouldFail) throw new Error(syntheticPath);
        return receipt;
      } },
    },
  };
  for (const isMainFrame of [false, true]) {
    vm.runInNewContext(source, {
      require: name => imports[name], window: { addEventListener() {} },
      process: { isMainFrame, argv: [], platform: 'win32' },
    });
    if (!isMainFrame) assert.equal(exposed, undefined);
  }
  assert.deepEqual(await exposed.pickEvaluationFolder('output'), receipt);
  assert.deepEqual(invokeArgs, [['dara:pick-evaluation-folder', 'output']]);
  shouldFail = true;
  await assert.rejects(exposed.pickEvaluationFolder('output'), denied);
});

async function withServer(handler, exercise) {
  const server = http.createServer(handler);
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  try {
    await exercise('http://127.0.0.1:' + server.address().port);
  } finally {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}

test('only the chosen path reaches the private HTTP route and only a validated receipt comes back', async () => {
  const hits = [];
  await withServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    hits.push({ method: req.method, url: req.url, headers: req.headers, json: JSON.parse(Buffer.concat(chunks)) });
    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' }).end(JSON.stringify(receipt));
  }, async origin => {
    assert.deepEqual(await helper.registerEvaluationFolder(origin, token, 'output', syntheticPath), receipt);
    await assert.rejects(helper.registerEvaluationFolder(origin + '/relative', token, 'output', syntheticPath), denied);
    await assert.rejects(helper.registerEvaluationFolder(origin, 'invalid-token', 'output', syntheticPath), denied);
    await assert.rejects(helper.registerEvaluationFolder(origin, token, 'output', 'relative'), denied);
    assert.equal(hits.length, 1);
    assert.equal(hits[0].method, 'POST');
    assert.equal(hits[0].url, '/_dara/evaluation-folder');
    assert.equal(hits[0].headers.origin, origin);
    assert.equal(hits[0].headers.authorization, 'Bearer ' + token);
    assert.deepEqual(hits[0].json, { purpose: 'output', path: syntheticPath });
  });
});

test('private HTTP rejects redirects, oversized bodies, path labels, invalid JSON and stalls', async () => {
  const cases = [
    ['redirect', (res) => res.writeHead(302, { Location: '/follow' }).end()],
    ['long', (res) => res.writeHead(200, { 'Content-Type': 'application/json' }).end('x'.repeat(5000))],
    ['path', (res) => res.writeHead(200, { 'Content-Type': 'application/json' })
      .end(JSON.stringify({ ...receipt, label: syntheticPath }))],
    ['extra', (res) => res.writeHead(200, { 'Content-Type': 'application/json' })
      .end(JSON.stringify({ ...receipt, path: syntheticPath }))],
    ['broken', (res) => res.writeHead(200, { 'Content-Type': 'application/json' }).end('{')],
    ['stall', () => {}],
  ];
  for (const [name, reply] of cases) {
    let hits = 0;
    await withServer((_req, res) => { hits++; reply(res); }, async origin => {
      await assert.rejects(helper.registerEvaluationFolder(origin, token, 'dataset', syntheticPath, 120), denied, name);
      assert.equal(hits, 1, name);
    });
  }
});
