'use strict';

const { execFile, spawn } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');
const { promisify } = require('node:util');
const { UpdateError } = require('./updates.cjs');

const execute = promisify(execFile);
const settingsKeys = ['SystemRoot', 'WINDIR', 'SystemDrive', 'TEMP', 'TMP',
  'USERPROFILE', 'LOCALAPPDATA', 'APPDATA'];

async function helper(operation, settings) {
  const windows = process.env.SystemRoot;
  if (process.platform !== 'win32' || !windows || !path.isAbsolute(windows)) throw new UpdateError('handoff');
  const system = path.join(windows, 'System32');
  const powershell = path.join(system, 'WindowsPowerShell', 'v1.0', 'powershell.exe');
  const script = await fs.readFile(path.join(__dirname, 'update-handoff.ps1'), 'utf8');
  const encoded = Buffer.from(script, 'utf16le').toString('base64');
  const args = ['-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded];
  const env = {};
  for (const key of settingsKeys) {
    if (process.env[key]) env[key] = process.env[key];
  }
  return { powershell, args, options: {
    windowsHide: true,
    env: { ...env, PATH: system, DARA_UPDATE_OPERATION: operation, ...settings },
  } };
}

async function makeUpdateStage(profile) {
  const directory = path.join(profile, 'dara-update-' + randomUUID());
  try {
    const info = await fs.lstat(profile);
    if (!info.isDirectory() || info.isSymbolicLink()
      || (await fs.realpath(profile)).toLowerCase() !== path.resolve(profile).toLowerCase()) {
      throw new UpdateError('staging');
    }
    const { powershell, args, options } = await helper('stage', { DARA_UPDATE_STAGE: directory });
    const result = await execute(powershell, args, { ...options, timeout: 15_000, maxBuffer: 1024 });
    if (result.stdout.trim() !== 'READY') throw new UpdateError('staging');
  } catch {
    throw new UpdateError('staging');
  }
  return directory;
}

function expectLine(child, expected) {
  return new Promise((resolve, reject) => {
    if (child.exitCode !== null || child.signalCode !== null) {
      reject(new UpdateError('handoff'));
      return;
    }
    let output = '';
    const timer = setTimeout(fail, 20_000);
    function cleanup() {
      clearTimeout(timer);
      child.stdout.off('data', read);
      child.off('close', fail);
      child.off('error', fail);
    }
    function fail() {
      cleanup();
      reject(new UpdateError('handoff'));
    }
    function read(chunk) {
      output += chunk.toString('utf8');
      if (output.length > 1024) {
        fail();
      } else if (output.includes('\n')) {
        if (output.trim() !== expected) {
          fail();
          return;
        }
        cleanup();
        resolve();
      }
    }
    child.stdout.on('data', read);
    child.once('close', fail);
    child.once('error', fail);
  });
}

async function prepareInstaller(download, restart) {
  const installation = restart ? {
    DARA_UPDATE_VERSION: download.version,
    DARA_UPDATE_CURRENT: restart.currentVersion,
    DARA_UPDATE_RESTART_ARGS: JSON.stringify(restart.launch),
  } : {};
  const { powershell, args, options } = await helper('relay', {
    DARA_UPDATE_STAGE: download.directory,
    DARA_UPDATE_FILE: download.file,
    DARA_UPDATE_BYTES: String(download.size),
    DARA_UPDATE_SHA256: download.digest,
    DARA_UPDATE_EXPIRES: String(download.expires),
    DARA_UPDATE_APP: process.execPath,
    DARA_UPDATE_PID: String(process.pid),
    ...installation,
  });
  // Windows PowerShell needs a native child to survive libuv killing its
  // direct child at app exit. The relay preserves the private pipe handshake.
  options.env.DARA_UPDATE_HELPER_CODE = args.at(-1);
  const child = spawn(powershell, args, { ...options, stdio: ['pipe', 'pipe', 'ignore'] });
  child.on('error', () => {});
  child.stdin.on('error', () => {});
  child.stdout.on('error', () => {});
  const abort = () => {
    child.stdin.end();
    if (child.pid !== undefined) child.kill();
  };
  try {
    await expectLine(child, 'READY');
  } catch (problem) {
    abort();
    throw problem;
  }
  return {
    abort,
    async arm() {
      const ready = expectLine(child, 'ARMED');
      child.stdin.end('GO\n');
      await ready;
      child.stdout.destroy();
      child.unref();
    },
  };
}

module.exports = { makeUpdateStage, prepareInstaller };
