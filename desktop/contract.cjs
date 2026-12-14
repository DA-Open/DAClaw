'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { parseArgs } = require('node:util');

const readinessPrefix = 'DARA_DESKTOP_READY ';
const identifier = /^[A-Za-z0-9_-]{1,100}$/;
const messageIdentifier = /^[A-Za-z0-9_-]{1,100}(?::(?:user|assistant))?$/;
const chatLocation = /^\/chat\/([A-Za-z0-9_-]{1,100})(?:\?message=([A-Za-z0-9_-]{1,100}(?:%3A(?:user|assistant))?))?$/;

function loopbackOrigin(value) {
  if (typeof value !== 'string' || !/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/.test(value)) return null;
  try {
    return new URL(value).origin === value ? value : null;
  } catch {
    return null;
  }
}

function localOriginFor(value, origin) {
  if (!origin) return false;
  try {
    const url = new URL(value);
    return url.protocol === 'http:' && url.origin === origin && !url.username && !url.password;
  } catch {
    return false;
  }
}

const appPage = /^\/(?:(?:settings|skills|watches|scheduled|leaderboard)|projects(?:\/[A-Za-z0-9_-]{1,100})?|chat\/[A-Za-z0-9_-]{1,100}|research(?:\/[A-Za-z0-9_-]{1,100})*|(?:data-agent|etl)(?:\/[A-Za-z0-9_-]{1,100})*)?$/;

function trustedAppPage(value, origin) {
  return localOriginFor(value, origin) && appPage.test(new URL(value).pathname);
}

function parseReadiness(line, nonce, expectedOrigin) {
  if (!line.startsWith(readinessPrefix)) return null;
  try {
    const { origin, nonce: echoed } = JSON.parse(line.slice(readinessPrefix.length));
    const valid = loopbackOrigin(origin);
    return echoed === nonce && valid && (!expectedOrigin || valid === expectedOrigin) ? valid : null;
  } catch {
    return null;
  }
}

function chatRoute(value) {
  const conversation = value?.conversationId;
  const message = value?.messageId;
  if (typeof conversation !== 'string' || !identifier.test(conversation)) return null;
  const base = '/chat/' + conversation;
  if (message === undefined) return base;
  return typeof message === 'string' && messageIdentifier.test(message) ? base + '?message=' + encodeURIComponent(message) : null;
}

function parseChatRoute(route) {
  if (typeof route !== 'string') return null;
  const parts = chatLocation.exec(route);
  if (!parts) return null;
  return chatRoute({ conversationId: parts[1], messageId: parts[2] ? decodeURIComponent(parts[2]) : undefined });
}

function parseLaunchArgs(args) {
  const { values } = parseArgs({
    args,
    options: { config: { type: 'string' }, conversation: { type: 'string' }, message: { type: 'string' } },
  });
  if (!values.config || !path.isAbsolute(values.config)) throw new Error('配置参数需要绝对路径。');
  const route = values.conversation || values.message
    ? chatRoute({ conversationId: values.conversation, messageId: values.message })
    : null;
  if ((values.conversation || values.message) && !route) throw new Error('会话或消息编号无效。');
  return { file: path.resolve(values.config), route };
}

function readConfig(file) {
  const contents = fs.readFileSync(file, 'utf8');
  if (Buffer.byteLength(contents) > 64 * 1024) throw new Error('配置文件过大。');
  const config = JSON.parse(contents.replace(/^\ufeff/, ''));
  const python = config?.python;
  if (!Array.isArray(python?.argv) || !python.argv.every((item) => typeof item === 'string' && !item.includes('\0'))
      || ![python?.executable, python?.cwd, config?.userData].every((item) => typeof item === 'string' && path.isAbsolute(item))) {
    throw new Error('配置需要完整的 Python 启动参数和绝对状态目录。');
  }
  if (config.origin !== undefined && !loopbackOrigin(config.origin)) throw new Error('配置的本机端口无效。');
  for (const field of ['hidden', 'notifications']) {
    if (config[field] !== undefined && typeof config[field] !== 'boolean') throw new Error('开关配置需要布尔值。');
  }
  return config;
}

function externalPage(value) {
  if (typeof value !== 'string' || value.length > 4096 || !/^https:\/\//i.test(value) || /[\s\\]/.test(value)) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== 'https:' || url.username || url.password || url.port ||
        !url.hostname.includes('.') || /(^|\.)localhost\.?$|(^|\.)local\.?$|^[\d.]+$/i.test(url.hostname)) return null;
    return url.href;
  } catch {
    return null;
  }
}

module.exports = { externalPage, chatRoute, localOriginFor, loopbackOrigin, parseChatRoute, parseLaunchArgs, parseReadiness, readConfig, trustedAppPage };
