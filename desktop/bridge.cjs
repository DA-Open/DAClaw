'use strict';

const { spawn } = require('node:child_process');
const { randomUUID } = require('node:crypto');
const { StringDecoder } = require('node:string_decoder');

const { parseReadiness } = require('./contract.cjs');

const startupTimeout = 30_000;
const shutdownTimeout = 3_000;
const maxLine = 4_096;

function startBridge(config, { onReady, onClose }) {
  const nonce = randomUUID();
  const child = spawn(config.python.executable, config.python.argv, {
    cwd: config.python.cwd,
    stdio: ['pipe', 'pipe', 'ignore'],
    shell: false,
    windowsHide: true,
    env: { ...process.env, DARA_DESKTOP_READY_NONCE: nonce },
  });
  const decoder = new StringDecoder('utf8');

  let pending = '';
  let dropping = false;
  let announced = false;
  let stopping = false;
  let stopped = false;
  let stopTimer;
  let enableStop;
  const closed = new Promise((resolve) => { enableStop = resolve; });
  const readyTimer = setTimeout(() => stop(), startupTimeout);

  function stop() {
    if (!stopping && !stopped) {
      stopping = true;
      clearTimeout(readyTimer);
      child.stdin.end();
      stopTimer = setTimeout(() => child.kill(), shutdownTimeout);
    }
    return closed;
  }

  child.stdin.on('error', () => {});
  child.on('error', stop);
  child.on('close', () => {
    stopped = true;
    clearTimeout(readyTimer);
    clearTimeout(stopTimer);
    enableStop();
    onClose();
  });
  child.stdout.on('data', (chunk) => {
    // Keep draining stdout, but never record launcher output or accept a second proof.
    if (announced || stopping) return;
    const pieces = decoder.write(chunk).split('\n');
    const ending = pieces.pop();
    for (const piece of pieces) {
      const line = pending + piece;
      const origin = !dropping && line.length <= maxLine
        ? parseReadiness(line.trimEnd(), nonce, config.origin)
        : null;
      pending = '';
      dropping = false;
      if (origin) {
        announced = true;
        clearTimeout(readyTimer);
        onReady(origin);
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
