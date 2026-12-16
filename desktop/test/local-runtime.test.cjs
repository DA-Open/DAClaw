'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const { desktopLaunch, localRequestHeaders } = require('../local-runtime.cjs');
const { startBridge } = require('../bridge.cjs');

test('installed launch uses only its payload and private Windows state', () => {
  const root = path.resolve('payload');
  const localAppData = path.resolve('user');
  const desktop = {
    packaged: true, platform: 'win32',
    executable: path.join(root, 'shell', 'DaraOS.exe'),
    localAppData,
    environment: { SYSTEMROOT: path.resolve('windows'), DARAOS_HARNESS_DATABASE_DSN: 'external',
      OPENAI_API_KEY: 'ambient', PYTHONPATH: 'outside', PATH: 'external', HTTP_PROXY: 'external' },
  };
  const { config } = desktopLaunch([], desktop);
  assert.equal(config.python.executable, path.join(root, 'runtime', 'python', 'python.exe'));
  assert.equal(config.python.cwd, path.join(root, 'app'));
  assert.equal(config.userData, path.join(localAppData, 'DaraOS-Desktop', 'profile'));
  assert.deepEqual(config.python.argv.slice(-6), [
    '--postgres-dir', path.join(root, 'runtime', 'postgresql'),
    '--state-dir', path.join(localAppData, 'DaraOS-Desktop', 'runtime'),
    '--web-dist', path.join(root, 'web-dist'),
  ]);
  assert.equal(config.python.env.DARAOS_HARNESS_DATABASE_DSN, undefined);
  assert.equal(config.python.env.OPENAI_API_KEY, undefined);
  assert.equal(config.python.env.HTTP_PROXY, undefined);
  assert(!config.python.env.PATH.includes('external'));
  assert(!config.python.env.PYTHONPATH.includes('outside'));
  assert.throws(() => desktopLaunch(['--local-data', path.resolve('tmp')], desktop));
  assert.throws(() => desktopLaunch(['--local-data', 'relative', '--hidden'], desktop));
  assert.equal(desktopLaunch(['--local-data', path.resolve('tmp'), '--hidden'], desktop).config.userData,
    path.resolve('tmp', 'profile'));
});

test('only explicit public DNS host names accompany an isolated launch', () => {
  const key = 'DARAOS_HARNESS_MODEL_PUBLIC_DNS_HOSTS';
  const launch = value => desktopLaunch([], {
    packaged: true, platform: 'win32', executable: path.resolve('payload/shell/DaraOS.exe'),
    localAppData: path.resolve('user'), environment: { SYSTEMROOT: path.resolve('Windows'), [key]: value },
  }).config.python.env;
  assert.equal(launch('api.example.com, model.example.org')[key], 'api.example.com, model.example.org');
  assert.equal(launch('https://api.example.com/path')[key], undefined);
  assert.equal(launch('*.example.org')[key], undefined);
});

test('only the active application top frame gets the managed account credential', () => {
  const origin = 'http://127.0.0.1:50101';
  const frame = { url: origin + '/projects' };
  const token = 'synthetic-credential';
  const details = { url: origin + '/api/harness/me/session', frame, initiatorOrigin: origin,
    requestHeaders: { authorization: 'ambient', 'Accept-Language': 'zh-CN' } };
  assert.deepEqual(localRequestHeaders(details, origin, token, frame), {
    Authorization: 'Bearer synthetic-credential', 'Accept-Language': 'zh-CN',
  });
  for (const changed of [
    { url: origin + '/assets/module.js' },
    { url: origin + '/_dara/evaluation-folder' },
    { url: 'http://127.0.0.1:50102/api/harness/me/session' },
    { initiatorOrigin: 'null' },
    { frame: { url: frame.url } },
    { frame: null },
  ]) {
    assert.equal(localRequestHeaders({ ...details, ...changed }, origin, token, frame), undefined);
  }
  assert.equal(localRequestHeaders(details, origin, undefined, frame), undefined);
});

test('Mac launch uses movable app resources and private Application Support state', () => {
  const appData = path.resolve('用户', 'Library', 'Application Support');
  const resourcesPath = path.resolve('移动 后', 'DaraOS.app', 'Contents', 'Resources');
  const root = path.join(resourcesPath, 'dara');
  const options = { platform: 'darwin', packaged: true, localAppData: appData, resourcesPath,
    environment: { HOME: path.resolve('用户'), TMPDIR: '/tmp', PATH: '/unsafe', PYTHONPATH: '/other',
      DARAOS_HARNESS_DATABASE_DSN: 'external', OPENAI_API_KEY: 'ambient' } };
  const { config } = desktopLaunch([], options);
  assert.equal(config.python.executable, path.join(root, 'runtime', 'python', 'bin', 'python3.13'));
  assert.equal(config.python.cwd, path.join(root, 'app'));
  assert.equal(config.userData, path.join(appData, 'DaraOS-Desktop', 'profile'));
  assert.deepEqual(config.python.argv.slice(-6), [
    '--postgres-dir', path.join(root, 'runtime', 'postgresql'),
    '--state-dir', path.join(appData, 'DaraOS-Desktop', 'runtime'),
    '--web-dist', path.join(root, 'web-dist'),
  ]);
  assert.equal(config.python.env.HOME, options.environment.HOME);
  assert.equal(config.python.env.PATH, '/usr/bin:/bin:/usr/sbin:/sbin');
  assert.equal(config.python.env.OPENAI_API_KEY, undefined);
  assert.equal(config.python.env.DARAOS_HARNESS_DATABASE_DSN, undefined);
  assert.throws(() => desktopLaunch([], { ...options, resourcesPath: 'relative' }));
});

test('managed evaluation runtime only receives an explicitly enabled and selected credential', () => {
  const root = path.resolve('payload');
  const options = {
    packaged: true, executable: path.join(root, 'shell', 'DaraOS.exe'),
    resourcesPath: path.join(root, 'Resources'), localAppData: path.resolve('user'),
  };
  const supplied = {
    OPENAI_API_KEY: 'ordinary-synthetic', OPENAI_OFFICIAL_KEY: 'official-synthetic',
    DARA_EVAL_ROOT: 'unrelated', HTTP_PROXY: 'unrelated',
  };
  const launch = (platform, extra) => desktopLaunch([], {
    ...options, platform, environment: { ...supplied, ...extra },
  }).config.python;
  for (const [platform, name, other] of [
    ['win32', 'OPENAI_OFFICIAL_KEY', 'OPENAI_API_KEY'],
    ['darwin', 'OPENAI_API_KEY', 'OPENAI_OFFICIAL_KEY'],
  ]) {
    const chosen = launch(platform, { DARA_EVAL_LOCAL_ENABLED: '1', DARA_EVAL_FORMAL_KEY_ENV: name });
    assert.equal(chosen.env[name], supplied[name]);
    assert.equal(chosen.env[other], undefined);
    assert.equal(chosen.env.DARA_EVAL_LOCAL_ENABLED, '1');
    assert.equal(chosen.env.DARA_EVAL_FORMAL_KEY_ENV, name);
    assert.equal(chosen.env.DARA_EVAL_ROOT, undefined);
    assert.equal(chosen.env.HTTP_PROXY, undefined);
    assert(!chosen.argv.some(value => value.includes(supplied[name])));

    for (const flags of [
      { DARA_EVAL_FORMAL_KEY_ENV: name },
      { DARA_EVAL_LOCAL_ENABLED: 'true', DARA_EVAL_FORMAL_KEY_ENV: name },
      { DARA_EVAL_LOCAL_ENABLED: '1', DARA_EVAL_FORMAL_KEY_ENV: name.toLowerCase() },
      { DARA_EVAL_LOCAL_ENABLED: '1', DARA_EVAL_FORMAL_KEY_ENV: 'HOME' },
    ]) {
      const closed = launch(platform, flags).env;
      assert.equal(closed.OPENAI_API_KEY, undefined);
      assert.equal(closed.OPENAI_OFFICIAL_KEY, undefined);
      assert.equal(closed.DARA_EVAL_LOCAL_ENABLED, flags.DARA_EVAL_LOCAL_ENABLED === '1' ? '1' : undefined);
      assert.equal(closed.DARA_EVAL_FORMAL_KEY_ENV, undefined);
    }
  }
});

test('the real launcher forwards only the selected evaluation credential in the child environment', async () => {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'dara-eval-bridge-test-'));
  const entry = path.join(folder, 'probe.cjs');
  const root = path.resolve('payload');
  const options = {
    packaged: true, executable: path.join(root, 'shell', 'DaraOS.exe'), localAppData: folder,
    resourcesPath: path.join(root, 'Resources'),
    environment: {
      SYSTEMROOT: process.env.SYSTEMROOT,
      DARA_EVAL_LOCAL_ENABLED: '1', DARA_EVAL_FORMAL_KEY_ENV: 'OPENAI_OFFICIAL_KEY',
      OPENAI_OFFICIAL_KEY: 'synthetic-selected', OPENAI_API_KEY: 'synthetic-excluded',
    },
  };
  const { config } = desktopLaunch([], options);
  fs.writeFileSync(entry, [
    "const env = process.env;",
    "if (env.OPENAI_OFFICIAL_KEY !== 'synthetic-selected' || env.OPENAI_API_KEY",
    "    || env.DARA_EVAL_FORMAL_KEY_ENV !== 'OPENAI_OFFICIAL_KEY' || env.DARA_EVAL_LOCAL_ENABLED !== '1') process.exit(3);",
    "process.stdin.resume();",
    "console.log('DARA_DESKTOP_READY ' + JSON.stringify({ origin: 'http://127.0.0.1:49323', nonce: env.DARA_DESKTOP_READY_NONCE }));",
  ].join('\n'));
  config.python.executable = process.execPath;
  config.python.cwd = folder;
  config.python.argv = [entry];
  let bridge;
  try {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('fixture readiness timed out')), 5000);
      bridge = startBridge(config, {
        onReady(origin) {
          clearTimeout(timer);
          if (origin === 'http://127.0.0.1:49323') resolve();
          else reject(new Error('incorrect fixture readiness'));
        },
        onClose() {
          clearTimeout(timer);
          reject(new Error('fixture exited before readiness'));
        },
      });
    });
    assert.equal(await bridge.stop(), true);
  } finally {
    await bridge?.stop();
    fs.unlinkSync(entry);
    fs.rmdirSync(folder);
  }
});

test('runtime dependency paths are independently opt-in and strictly named', () => {
  const root = path.resolve('payload');
  const pathNames = ['DARA_EVAL_SOFFICE', 'DARA_APPWORLD_PYTHON', 'DARA_EVAL_SHEET_GRADER',
    'DARA_EVAL_GAIA2_PYTHON', 'DARA_EVAL_GAIA2_CLOCK', 'DARA_EVAL_TAU2_PYTHON', 'DARA_EVAL_MAB_PYTHON',
    'DARA_EVAL_NODE', 'DARA_EVAL_PARE_PYTHON', 'DARA_EVAL_HALO_PYTHON', 'DARA_METRIC_PYTHON'];
  const configured = Object.fromEntries(pathNames.map((name, index) => [name, path.join(root, '合成', String(index))]));
  for (const platform of ['win32', 'darwin']) {
    const launch = extra => desktopLaunch([], {
      packaged: true, platform, executable: path.join(root, 'shell', 'DaraOS.exe'), resourcesPath: root,
      localAppData: path.resolve('test-user'), environment: { ...configured, ...extra },
    }).config.python.env;
    const disabled = launch({ DARA_EVAL_DATASCI_RUNTIME: 'wsl-ubuntu-docker' });
    assert(pathNames.every(name => disabled[name] === undefined));
    assert.equal(disabled.DARA_EVAL_DATASCI_RUNTIME, undefined);
    const enabled = launch({
      DARA_EVAL_LOCAL_ENABLED: '1', DARA_EVAL_DATASCI_RUNTIME: 'wsl-ubuntu-docker',
      DARA_EVAL_OTHER_TOKEN: 'foreign-synthetic', OPENAI_API_KEY: 'unselected-synthetic',
    });
    assert.deepEqual(Object.fromEntries(pathNames.map(name => [name, enabled[name]])), configured);
    assert.equal(enabled.DARA_EVAL_DATASCI_RUNTIME, 'wsl-ubuntu-docker');
    assert.equal(enabled.DARA_EVAL_OTHER_TOKEN, undefined);
    assert.equal(enabled.OPENAI_API_KEY, undefined);
    const invalid = launch({ DARA_EVAL_LOCAL_ENABLED: '1', DARA_EVAL_DATASCI_RUNTIME: 'docker',
      DARA_EVAL_GAIA2_CLOCK: '  ' });
    assert.equal(invalid.DARA_EVAL_GAIA2_CLOCK, undefined);
    assert.equal(invalid.DARA_EVAL_DATASCI_RUNTIME, undefined);
  }
});
