'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');
const { chatRoute, localOriginFor, loopbackOrigin, parseChatRoute, parseReadiness, trustedAppPage } = require('../contract.cjs');

const origin = 'http://127.0.0.1:18754';

test('loopback readiness is pinned to this child and to the configured application source', () => {
  const ready = (echo, url) => 'DARA_DESKTOP_READY ' + JSON.stringify({ nonce: echo, origin: url });
  assert.equal(parseReadiness(ready('fresh', origin), 'fresh', origin), origin);
  assert.equal(parseReadiness(ready('fresh', origin), 'fresh'), origin);
  assert.equal(parseReadiness(ready('old', origin), 'fresh', origin), null);
  assert.equal(parseReadiness(ready('fresh', 'http://127.0.0.1:18900'), 'fresh', origin), null);
  assert.equal(parseReadiness(ready('fresh', 'https://example.org:18900'), 'fresh'), null);
  assert.equal(parseReadiness('DARA_DESKTOP_READY null', 'fresh', origin), null);
  assert.equal(loopbackOrigin('http://127.0.0.1:65536'), null);
  assert.equal(loopbackOrigin(origin + '/chat'), null);
});

test('normal conversation navigation, verified report origin and forbidden cross-origin URLs', () => {
  assert.equal(localOriginFor(origin + '/chat/cc_1?message=mm-1', origin), true);
  for (const url of ['http://localhost:18754/', origin + '0/',
    'http://username:pass@127.0.0.1:18754/', 'blob:' + origin + '/doc',
    'file:///C:/elsewhere', 'https://example.org']) {
    assert.equal(localOriginFor(url, origin), false, url);
  }
});

test('native activation encodes only an existing chat route shape', () => {
  assert.equal(chatRoute({ conversationId: 'cc_1', messageId: 'mm-1' }), '/chat/cc_1?message=mm-1');
  assert.equal(chatRoute({ conversationId: 'cc_1' }), '/chat/cc_1');
  assert.equal(chatRoute({ conversationId: 'cc_1', messageId: {'text': 'mm'} }), null);
  assert.equal(chatRoute({ conversationId: '../cc' }), null);
  assert.equal(chatRoute({ conversationId: 'cc_1', messageId: 'mm&other=private' }), null);
});

test('a same-origin API artifact is not allowed to become a privileged top-level page', () => {
  assert.equal(trustedAppPage(origin + '/chat/c_1?message=m_1', origin), true);
  assert.equal(trustedAppPage(origin + '/settings', origin), true);
  assert.equal(trustedAppPage(origin + '/api/harness/artifacts/raw.html', origin), false);
  assert.equal(trustedAppPage(origin + '/assets/chunk.js', origin), false);
});

test('the desktop credential binding changes with the account, upstream, app port, and profile', () => {
  const { rememberBinding } = require('../credentials.cjs');
  const python = { argv: ['-m', 'scripts.harness.remote_folder_bridge', '--upstream', 'https://api.example',
    '--actor', 'owner', '--scope', 'workspace'] };
  const config = { origin, userData: 'profile-a', python };
  const binding = rememberBinding(config);
  assert.equal(typeof binding, 'string');
  assert.notEqual(rememberBinding({ ...config, userData: 'profile-b' }), binding);
  assert.notEqual(rememberBinding({ ...config, origin: 'http://127.0.0.1:19888' }), binding);
  for (const replacement of [['owner', 'peer'], ['workspace', 'lab'], ['https://api.example', 'https://other.example']]) {
    const argv = python.argv.map((value) => value === replacement[0] ? replacement[1] : value);
    assert.notEqual(rememberBinding({ ...config, python: { argv } }), binding);
  }
  assert.equal(rememberBinding({ ...config, origin: undefined }), null);
});

test('the bridge equals-form arguments bind the same trusted desktop account', () => {
  const { rememberBinding } = require('../credentials.cjs');
  const start = ['-m', 'scripts.harness.remote_folder_bridge'];
  const config = (argv) => ({ origin, userData: 'profile-a', python: { argv: [...start, ...argv] } });
  const pairs = ['--scope', 'workspace', '--actor', 'owner', '--upstream', 'https://api.example'];
  const equals = ['--scope=workspace', '--actor=owner', '--upstream=https://api.example'];
  assert.equal(rememberBinding(config(pairs)), rememberBinding(config(equals)));
  assert.equal(rememberBinding(config([...equals, '--actor=other'])), null);
  assert.equal(rememberBinding(config(['--scope=', ...equals.slice(1)])), null);
});

test('an actual dialogue reply suffix retains a safe same-origin deep link', () => {
  const target = '/chat/conv_1?message=msg_1%3Aassistant';
  assert.equal(chatRoute({ conversationId: 'conv_1', messageId: 'msg_1:assistant' }), target);
  assert.equal(parseChatRoute(target), target);
  assert.equal(chatRoute({ conversationId: 'conv_1', messageId: 'msg_1:other' }), null);
  assert.equal(parseChatRoute(target + '&next=outside'), null);
});

test('external references open only public HTTPS browser destinations', () => {
  const { externalPage } = require('../contract.cjs');
  assert.equal(externalPage('https://example.org/path?q=1#item'), 'https://example.org/path?q=1#item');
  for (const url of ['http://example.org', 'javascript:void(0)', 'file:///a', 'https://a:pwd@example.org/',
    'https://127.0.0.1', 'https://[::1]/', 'https://app.local', 'https://x.test:3040/', 'https://bad.test\\host']) {
    assert.equal(externalPage(url), null);
  }
});
