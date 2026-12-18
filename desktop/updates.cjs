'use strict';

const { createHash, createPublicKey, randomUUID, timingSafeEqual, verify } = require('node:crypto');
const fs = require('node:fs');
const fsp = require('node:fs/promises');
const http = require('node:http');
const https = require('node:https');
const path = require('node:path');
const { Transform } = require('node:stream');
const { pipeline } = require('node:stream/promises');

const maxManifest = 16 * 1024;
const githubFeed = 'https://raw.githubusercontent.com/DA-Open/DAClaw/daraos-updates/';
const githubInstaller = 'https://github.com/DA-Open/DAClaw/releases/download/daraos-v';
const maxAsset = 512 * 1024 * 1024;
const maxValidity = 30 * 24 * 60 * 60 * 1000;
const clockTolerance = 5 * 60 * 1000;
const digestPattern = /^[a-f0-9]{64}$/;
const commitPattern = /^[a-f0-9]{40}$/;
const metadataKeys = ['version', 'commit', 'architecture', 'api_compat', 'pg_schema'];
const assetPattern = /^DaraOS-Setup(?:-[A-Za-z0-9][A-Za-z0-9.-]{0,80})?\.exe$/;
const utf8 = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });

class UpdateError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

function requireUpdate(condition, code) {
  if (!condition) throw new UpdateError(code);
}

function objectShape(value, required, optional = []) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    && required.every(key => Object.hasOwn(value, key))
    && Object.keys(value).every(key => required.includes(key) || optional.includes(key));
}

function parseJson(bytes, code) {
  try {
    return JSON.parse(utf8.decode(bytes));
  } catch {
    throw new UpdateError(code);
  }
}

function versionParts(value) {
  if (typeof value !== 'string' || !/^(?:0|[1-9]\d{0,4})(?:\.(?:0|[1-9]\d{0,4})){2}$/.test(value)) return null;
  const parts = value.split('.').map(Number);
  return parts.every(part => part <= 65535) ? parts : null;
}

function compareVersion(left, right) {
  const a = versionParts(left);
  const b = versionParts(right);
  requireUpdate(a && b, 'manifest');
  return (a[0] - b[0]) || (a[1] - b[1]) || (a[2] - b[2]);
}

function validBuild(value) {
  return objectShape(value, metadataKeys)
    && versionParts(value.version)
    && typeof value.commit === 'string' && commitPattern.test(value.commit)
    && ['windows-x64', 'windows-arm64'].includes(value.architecture)
    && typeof value.api_compat === 'string' && /^[a-z][a-z0-9-]{0,31}$/.test(value.api_compat)
    && typeof value.pg_schema === 'string' && /^[a-z0-9][a-z0-9_]{0,63}$/.test(value.pg_schema);
}

function validateTrust(value) {
  requireUpdate(objectShape(value, ['feed_url', 'public_key'], ['allow_loopback_http'])
    && typeof value.feed_url === 'string' && value.feed_url.length <= 2048
    && !/[\u0000-\u0020\u007f\\]/.test(value.feed_url)
    && (value.allow_loopback_http === undefined || typeof value.allow_loopback_http === 'boolean')
    && typeof value.public_key === 'string' && value.public_key.length <= 512
    && /^-----BEGIN PUBLIC KEY-----\r?\n[A-Za-z0-9+/=\r\n]+-----END PUBLIC KEY-----\r?\n?$/.test(value.public_key), 'config');
  try {
    const url = new URL(value.feed_url);
    const clearLoopback = value.allow_loopback_http === true
      && /^http:\/\/127\.0\.0\.1(?::[0-9]{1,5})?\//.test(value.feed_url)
      && url.protocol === 'http:' && url.hostname === '127.0.0.1';
    requireUpdate(((url.protocol === 'https:' && value.feed_url.startsWith('https://')) || clearLoopback)
      && !url.username && !url.password
      && !url.search && !url.hash && url.pathname.endsWith('/'), 'config');
    const key = createPublicKey(value.public_key);
    requireUpdate(key.asymmetricKeyType === 'ed25519', 'config');
    return { url, key, keyPem: key.export({ type: 'spki', format: 'pem' }), clearLoopback };
  } catch {
    throw new UpdateError('config');
  }
}

function readBoundedJson(filename) {
  const stat = fs.lstatSync(filename);
  requireUpdate(stat.isFile() && stat.size <= maxManifest, 'config');
  const descriptor = fs.openSync(filename, 'r');
  try {
    const data = Buffer.alloc(maxManifest + 1);
    const length = fs.readSync(descriptor, data);
    requireUpdate(length <= maxManifest && length === fs.fstatSync(descriptor).size, 'config');
    return parseJson(data.subarray(0, length), 'config');
  } finally {
    fs.closeSync(descriptor);
  }
}

function updateTrustFile(filename) {
  const trust = validateTrust(readBoundedJson(filename));
  return {
    feed_url: trust.url.href,
    public_key: trust.keyPem,
    ...(trust.clearLoopback ? { allow_loopback_http: true } : {}),
  };
}

function loadUpdateSettings(directory, currentVersion, packaged) {
  if (!packaged) return { status: 'unconfigured', currentVersion };
  try {
    let rawTrust;
    try {
      rawTrust = readBoundedJson(path.join(directory, 'update-config.json'));
    } catch (problem) {
      if (problem.code === 'ENOENT') return { status: 'unconfigured', currentVersion };
      throw problem;
    }
    const trust = validateTrust(rawTrust);
    const build = readBoundedJson(path.join(directory, 'dara-build.json'));
    requireUpdate(validBuild(build) && build.version === currentVersion && build.architecture === 'windows-x64', 'config');
    return { status: 'configured', currentVersion, trust, build };
  } catch {
    return { status: 'config', currentVersion };
  }
}

function utcTime(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z$/.test(value)) return NaN;
  const time = Date.parse(value);
  if (!Number.isFinite(time)) return NaN;
  const expected = value.length === 20 ? value.replace(/Z$/, '.000Z') : value;
  return new Date(time).toISOString() === expected ? time : NaN;
}

function assertFresh(manifest, now) {
  const issued = utcTime(manifest.issued_at);
  const expires = utcTime(manifest.expires_at);
  requireUpdate(Number.isFinite(issued) && Number.isFinite(expires)
    && expires > issued && expires - issued <= maxValidity, 'manifest');
  requireUpdate(issued <= now + clockTolerance && expires > now, 'expired');
}

function signedRelease(bytes, signed, settings, now) {
  const signature = signed.toString('latin1').replace(/\r?\n$/, '');
  requireUpdate(/^[A-Za-z0-9+/]{86}==$/.test(signature), 'signature');
  const decoded = Buffer.from(signature, 'base64');
  requireUpdate(decoded.toString('base64') === signature
    && verify(null, bytes, settings.trust.key, decoded), 'signature');
  const value = parseJson(bytes, 'manifest');
  requireUpdate(objectShape(value, [...metadataKeys, 'issued_at', 'expires_at', 'asset'], ['notes'])
    && validBuild(Object.fromEntries(metadataKeys.map(key => [key, value[key]])))
    && objectShape(value.asset, ['name', 'bytes', 'sha256'])
    && typeof value.asset.name === 'string' && assetPattern.test(value.asset.name)
    && Number.isSafeInteger(value.asset.bytes) && value.asset.bytes > 0 && value.asset.bytes <= maxAsset
    && typeof value.asset.sha256 === 'string' && digestPattern.test(value.asset.sha256)
    && (value.notes === undefined || (typeof value.notes === 'string' && value.notes.length <= 1200
      && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\u202a-\u202e\u2066-\u2069]/.test(value.notes))), 'manifest');
  assertFresh(value, now);
  requireUpdate(value.api_compat === settings.build.api_compat
    && value.pg_schema === settings.build.pg_schema
    && value.architecture === settings.build.architecture, 'incompatible');
  return value;
}

async function readResponse(url, seconds, consume, githubAsset = false) {
  const protocol = url.protocol === 'https:' ? https : http;
  try {
    return await new Promise((resolve, reject) => {
      const request = protocol.get(url, {
        agent: false,
        signal: AbortSignal.timeout(seconds * 1000),
        headers: { 'Accept-Encoding': 'identity', 'User-Agent': 'DaraOS-Update' },
      }, (response) => {
        // GitHub redirects each public asset to a short-lived CDN URL. Other
        // feeds and the signed channel must still return the bytes directly.
        if (url.href === githubFeed + 'stable.json' && response.statusCode === 404) {
          response.destroy();
          resolve(null);
          return;
        }
        if (githubAsset && response.statusCode === 302 && response.headers.location) {
          response.destroy();
          try {
            const target = new URL(response.headers.location);
            requireUpdate(['https://release-assets.githubusercontent.com', 'https://objects.githubusercontent.com']
              .includes(target.origin) && !target.username && !target.password && !target.hash, 'network');
            resolve(readResponse(target, seconds, consume));
          } catch {
            reject(new UpdateError('network'));
          }
          return;
        }
        if (response.statusCode !== 200
          || (response.headers['content-encoding'] ?? 'identity') !== 'identity') {
          response.destroy();
          reject(new UpdateError('network'));
          return;
        }
        Promise.resolve().then(() => consume(response)).then(resolve, reject)
          .finally(() => response.destroy());
      });
      request.on('error', reject);
    });
  } catch (problem) {
    if (problem instanceof UpdateError) throw problem;
    throw new UpdateError('network');
  }
}

function fetchBytes(url, upperBound) {
  return readResponse(url, 15, async (response) => {
    const length = response.headers['content-length'];
    requireUpdate(length === undefined || Number(length) <= upperBound, 'manifest');
    let size = 0;
    const chunks = [];
    for await (const chunk of response) {
      size += chunk.length;
      requireUpdate(size <= upperBound, 'manifest');
      chunks.push(chunk);
    }
    return Buffer.concat(chunks, size);
  });
}

async function channelRelease(settings, now) {
  const feed = settings.trust.url;
  if (feed.href !== githubFeed) {
    const [raw, signature] = await Promise.all([
      fetchBytes(new URL('release-manifest.json', feed), maxManifest),
      fetchBytes(new URL('release-manifest.sig', feed), 128),
    ]);
    return { ...signedRelease(raw, signature, settings, now()), feed };
  }
  // One file keeps the manifest and signature atomic even with CDN caching.
  // Derive the asset path only from the signed version, never from a redirect
  // or repository-supplied base URL.
  const bytes = await fetchBytes(new URL('stable.json', feed), 2 * maxManifest);
  if (bytes === null) return null;
  const envelope = parseJson(bytes, 'manifest');
  requireUpdate(objectShape(envelope, ['manifest', 'signature'])
    && typeof envelope.manifest === 'string' && typeof envelope.signature === 'string'
    && Buffer.byteLength(envelope.manifest) <= maxManifest && envelope.signature.length <= 128, 'manifest');
  const release = signedRelease(Buffer.from(envelope.manifest), Buffer.from(envelope.signature), settings, now());
  requireUpdate(release.asset.name === 'DaraOS-Setup.exe', 'manifest');
  return { ...release, feed: new URL(githubInstaller + release.version + '/'), github: true };
}

function releasePin(profile, trust) {
  const channel = createHash('sha256').update(trust.url.href).update('\0').update(trust.keyPem).digest('hex');
  const file = path.join(profile, 'dara-update-floor.json');
  return {
    async load() {
      try {
        const value = readBoundedJson(file);
        requireUpdate(objectShape(value, ['channel', 'version', 'stamp'])
          && typeof value.channel === 'string' && digestPattern.test(value.channel)
          && versionParts(value.version) && typeof value.stamp === 'string' && value.stamp.length <= 240, 'staging');
        return value.channel === channel ? value : undefined;
      } catch (problem) {
        if (problem.code === 'ENOENT') return undefined;
        throw new UpdateError('staging');
      }
    },
    async save(version, stamp) {
      const temporary = file + '.' + randomUUID() + '.tmp';
      try {
        await fsp.writeFile(temporary, JSON.stringify({ channel, version, stamp }), { flag: 'wx', mode: 0o600 });
        await fsp.rename(temporary, file);
      } catch {
        await fsp.unlink(temporary).catch(() => {});
        throw new UpdateError('staging');
      }
    },
  };
}

function createUpdater(settings, { clock = Date.now, makeStage, pin } = {}) {
  let candidate;
  let staged;
  let lastVersion = settings.currentVersion;
  let lastDigest = settings.build?.commit;

  async function check() {
    if (settings.status !== 'configured') return { status: settings.status, currentVersion: settings.currentVersion };
    candidate = undefined;
    const prior = await pin?.load();
    if (prior && compareVersion(prior.version, lastVersion) > 0) {
      lastVersion = prior.version;
      lastDigest = prior.stamp;
    }
    const manifest = await channelRelease(settings, clock);
    if (!manifest) {
      requireUpdate(!prior && lastVersion === settings.currentVersion, 'network');
      return { status: 'empty', currentVersion: settings.currentVersion };
    }
    const order = compareVersion(manifest.version, lastVersion);
    const stamp = [manifest.commit, manifest.asset.sha256, manifest.asset.bytes, manifest.asset.name].join(':');
    requireUpdate(order >= 0 && (order > 0 || (manifest.version === settings.currentVersion
      ? manifest.commit === lastDigest : stamp === lastDigest)), 'rollback');
    if (order > 0) {
      await pin?.save(manifest.version, stamp);
      lastVersion = manifest.version;
      lastDigest = stamp;
    }
    if (manifest.version === settings.currentVersion) return { status: 'current', currentVersion: settings.currentVersion };
    candidate = manifest;
    return { status: 'available', currentVersion: settings.currentVersion, version: manifest.version,
      notes: manifest.notes ?? '' };
  }

  async function download(version) {
    const release = candidate;
    requireUpdate(release && release.version === version, 'manifest');
    assertFresh(release, clock());
    if (staged) {
      const old = staged;
      staged = undefined;
      if (old.version === version && await hasDigest(old)) {
        // The signed producer may renew the validity window for the same bytes.
        staged = { ...old, expires: utcTime(release.expires_at) };
        assertFresh(release, clock());
        return staged;
      }
      await removeStage(old.file, old.directory);
    }
    const directory = await makeStage();
    const file = path.join(directory, release.asset.name);
    try {
      const hash = createHash('sha256');
      let size = 0;
      await readResponse(new URL(release.asset.name, release.feed), 600, async (response) => {
        const length = response.headers['content-length'];
        requireUpdate(length === undefined || Number(length) === release.asset.bytes, 'integrity');
        const count = new Transform({
          transform(chunk, _encoding, callback) {
            size += chunk.length;
            if (size > release.asset.bytes) {
              callback(new UpdateError('integrity'));
              return;
            }
            hash.update(chunk);
            callback(null, chunk);
          },
        });
        await pipeline(response, count, fs.createWriteStream(file, { flags: 'wx', mode: 0o600 }));
      }, release.github);
      requireUpdate(size === release.asset.bytes
        && timingSafeEqual(hash.digest(), Buffer.from(release.asset.sha256, 'hex')), 'integrity');
      assertFresh(release, clock());
      staged = { directory, file, version, size, digest: release.asset.sha256, expires: utcTime(release.expires_at) };
      return staged;
    } catch (problem) {
      await removeStage(file, directory);
      if (problem instanceof UpdateError) throw problem;
      throw new UpdateError('download');
    }
  }

  return { check, download };
}

async function removeStage(file, directory) {
  await fsp.unlink(file).catch(() => {});
  await fsp.rmdir(directory).catch(() => {});
}

async function hasDigest(stage) {
  try {
    const stat = await fsp.lstat(stage.file);
    if (!stat.isFile() || stat.size !== stage.size) return false;
    let size = 0;
    const hash = createHash('sha256');
    for await (const chunk of fs.createReadStream(stage.file)) {
      size += chunk.length;
      if (size > stage.size) return false;
      hash.update(chunk);
    }
    return size === stage.size && hash.digest('hex') === stage.digest;
  } catch {
    return false;
  }
}

module.exports = { UpdateError, createUpdater, loadUpdateSettings, releasePin, updateTrustFile, githubFeed };
