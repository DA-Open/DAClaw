'use strict';

const assert = require('node:assert/strict');
const path = require('node:path');
const { test } = require('node:test');
const { desktopLaunch, localRequestHeaders } = require('../local-runtime.cjs');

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
