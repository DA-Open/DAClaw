'use strict';

const { createHash, randomUUID } = require('node:crypto');
const fs = require('node:fs/promises');
const http = require('node:http');
const path = require('node:path');

const tokenPattern = /^[\x21-\x7e]{1,4096}$/;

function rememberBinding(config) {
  const argv = config.python.argv;
  if (!config.origin || argv[0] !== '-m' || argv[1] !== 'scripts.harness.remote_folder_bridge') return null;
  const values = {};
  for (let index = 2; index < argv.length; index++) {
    const argument = argv[index];
    const equals = argument.indexOf('=');
    const key = equals === -1 ? argument : argument.slice(0, equals);
    if (!key.startsWith('--') || key in values) return null;
    const value = equals === -1 ? argv[++index] : argument.slice(equals + 1);
    if (!value) return null;
    values[key] = value;
  }
  if (!values['--scope'] || !values['--actor'] || !values['--upstream']) return null;
  const profile = path.resolve(config.userData).toLowerCase();
  return createHash('sha256').update(JSON.stringify([
    config.origin, profile, values['--scope'], values['--actor'], values['--upstream'],
  ])).digest('hex');
}

function verifyOwner(origin, token) {
  return new Promise((resolve) => {
    const url = new URL('/api/harness/me/local-session', origin);
    const probe = http.get(url, {
      signal: AbortSignal.timeout(4_000),
      headers: { Authorization: 'Bearer ' + token, 'Sec-Fetch-Site': 'same-origin' },
    }, (response) => {
      response.resume();
      resolve(response.statusCode ?? 503);
    });
    probe.on('error', () => resolve(503));
  });
}

function credentialStore(config, safeStorage, verify = verifyOwner) {
  const binding = process.platform === 'win32' && rememberBinding(config);
  const supported = async () => Boolean(binding && await safeStorage.isAsyncEncryptionAvailable());
  if (!binding) return { supported };
  const file = path.join(config.userData, 'dara-remember-' + binding + '.bin');
  let active;
  let serial = Promise.resolve();

  function enqueue(operation) {
    const result = serial.then(operation);
    serial = result.catch(() => {});
    return result;
  }

  function remove() {
    return fs.rm(file, { force: true });
  }

  return {
    supported,
    restore: () => enqueue(async () => {
      let token = active;
      if (!token && await supported()) {
        try {
          const encrypted = await fs.readFile(file);
          const { result } = await safeStorage.decryptStringAsync(encrypted);
          const saved = JSON.parse(result);
          if (saved?.binding === binding) token = saved.token;
        } catch {
          return null;
        }
      }
      if (typeof token !== 'string' || !tokenPattern.test(token)) return null;
      const status = await verify(config.origin, token);
      if ([401, 403, 404].includes(status)) {
        active = undefined;
        await remove();
      }
      return status === 200 ? token : null;
    }),
    login: (token, remember) => enqueue(async () => {
      if (typeof token !== 'string' || !tokenPattern.test(token)
          || await verify(config.origin, token) !== 200) return false;
      if (remember === false) {
        await remove();
        active = token;
        return true;
      }
      if (remember !== true || !await supported()) return false;
      const encrypted = await safeStorage.encryptStringAsync(JSON.stringify({ binding, token }));
      const staged = file + '.' + randomUUID() + '.tmp';
      try {
        await fs.writeFile(staged, encrypted, { flag: 'wx', mode: 0o600 });
        await fs.rename(staged, file);
        active = token;
        return true;
      } finally {
        await fs.rm(staged, { force: true });
      }
    }),
    forget: () => enqueue(async () => {
      active = undefined;
      await remove();
    }),
  };
}

module.exports = { credentialStore, rememberBinding };
