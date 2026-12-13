'use strict';

const { spawn } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const { StringDecoder } = require('node:string_decoder');

const { parseReadiness } = require('./contract.cjs');
const { newLocalSession } = require('./local-runtime.cjs');

const startupTimeout = 30_000;
const shutdownTimeout = 3_000;
const maxLine = 4_096;
const phasePrefix = 'DARA_DESKTOP_PHASE ';
const phases = new Set(['state', 'database', 'database_path', 'migration', 'services']);

function startBridge(config, { onReady, onClose }) {
  const nonce = randomUUID();
  const token = config.managedLocal ? newLocalSession() : undefined;
  const env = { ...(config.python.env || process.env), DARA_DESKTOP_READY_NONCE: nonce };
  if (token) env.DARA_DESKTOP_SESSION_TOKEN = token;
  const child = spawn(config.python.executable, config.python.argv, {
    cwd: config.python.cwd,
    stdio: ['pipe', 'pipe', 'ignore'],
    shell: false,
    windowsHide: true,
    env,
  });
  const decoder = new StringDecoder('utf8');

  let pending = '';
  let dropping = false;
  let announced = false;
  let stopping = false;
  let stopped = false;
  let phase = 'state';
  let stopTimer;
  let enableStop;
  const closed = new Promise((resolve) => { enableStop = resolve; });
  const readyTimer = setTimeout(() => stop(), config.managedLocal ? 120_000 : startupTimeout);

  function stop() {
    if (!stopping && !stopped) {
      stopping = true;
      clearTimeout(readyTimer);
      child.stdin.end();
      stopTimer = setTimeout(() => child.kill(), config.managedLocal ? 25_000 : shutdownTimeout);
    }
    return closed;
  }

  child.stdin.on('error', () => {});
  child.on('error', stop);
  child.on('close', (code) => {
    stopped = true;
    clearTimeout(readyTimer);
    clearTimeout(stopTimer);
    enableStop(code === 0);
    onClose(config.managedLocal ? phase : undefined);
  });
  child.stdout.on('data', (chunk) => {
    // Keep draining stdout, but never record launcher output or accept a second proof.
    if (announced || stopping) return;
    const pieces = decoder.write(chunk).split('\n');
    const ending = pieces.pop();
    for (const piece of pieces) {
      const line = pending + piece;
      const complete = !dropping && line.length <= maxLine;
      const normalized = complete ? line.trimEnd() : '';
      if (config.managedLocal && normalized.startsWith(phasePrefix)) {
        const reported = normalized.slice(phasePrefix.length);
        if (phases.has(reported)) phase = reported;
      }
      const origin = parseReadiness(normalized, nonce, config.origin);
      pending = '';
      dropping = false;
      if (origin) {
        announced = true;
        clearTimeout(readyTimer);
        onReady(origin, token);
        return;
      }
    }
    if (!dropping) {
      pending += ending;
      if (pending.length > maxLine) {
        dropping = true;
        pending = '';
      }
    }
  });
  return { stop, pid: child.pid };
}

module.exports = { startBridge };
