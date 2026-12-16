'use strict';

const path = require('node:path');
const { randomBytes } = require('node:crypto');
const { parseArgs } = require('node:util');
const { localOriginFor, parseLaunchArgs, readConfig, trustedAppPage } = require('./contract.cjs');

const systemEnvironment = ['SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'LOCALAPPDATA', 'USERPROFILE'];
const evaluationKeyNames = new Set(['OPENAI_API_KEY', 'OPENAI_OFFICIAL_KEY']);
const evaluationPaths = [
  'DARA_EVAL_SOFFICE', 'DARA_APPWORLD_PYTHON', 'DARA_EVAL_SHEET_GRADER', 'DARA_EVAL_GAIA2_PYTHON',
  'DARA_EVAL_GAIA2_CLOCK', 'DARA_EVAL_TAU2_PYTHON', 'DARA_EVAL_MAB_PYTHON', 'DARA_EVAL_NODE',
  'DARA_EVAL_PARE_PYTHON', 'DARA_EVAL_HALO_PYTHON', 'DARA_METRIC_PYTHON',
  'DARA_EVAL_APPWORLD_GRADER', 'DARA_EVAL_APPWORLD_GRADER_SHA256', 'DARA_EVAL_GAIA2_ARCHIVE',
];

function desktopLaunch(args, { packaged, executable, localAppData, environment, platform = process.platform, resourcesPath }) {
  if (!packaged || args.some((arg) => arg === '--config' || arg.startsWith('--config='))) {
    const invocation = parseLaunchArgs(args);
    return { invocation, config: readConfig(invocation.file) };
  }
  const { values } = parseArgs({ args, options: {
    'local-data': { type: 'string' }, hidden: { type: 'boolean' },
  } });
  const override = values['local-data'];
  if (override !== undefined && (!values.hidden || !path.isAbsolute(override))) {
    throw new Error('隔离测试状态目录必须是绝对路径，并配合 --hidden 使用。');
  }
  const mac = platform === 'darwin';
  if (!path.isAbsolute(localAppData || '') || (mac && !path.isAbsolute(resourcesPath || ''))) {
    throw new Error('没有可用的应用资源或用户数据目录。');
  }
  const root = mac ? path.join(resourcesPath, 'dara') : path.dirname(path.dirname(executable));
  const folder = override ? path.resolve(override) : path.join(localAppData, 'DaraOS-Desktop');
  const appRoot = path.join(root, 'app');
  const python = path.join(root, 'runtime', 'python', mac ? 'bin/python3.13' : 'python.exe');
  const userData = path.join(folder, 'profile');
  const env = {};
  for (const name of mac ? ['HOME', 'TMPDIR', 'USER', 'LOGNAME'] : systemEnvironment) {
    if (environment[name]) env[name] = environment[name];
  }
  const evaluationKey = environment.DARA_EVAL_FORMAL_KEY_ENV;
  // Carry the same explicit public hostname list as the web service, never its proxy or keys.
  const modelHosts = environment.DARAOS_HARNESS_MODEL_PUBLIC_DNS_HOSTS;
  if (modelHosts && /^[a-z0-9., -]{1,2048}$/i.test(modelHosts)) {
    env.DARAOS_HARNESS_MODEL_PUBLIC_DNS_HOSTS = modelHosts;
  }
  if (environment.DARA_EVAL_LOCAL_ENABLED === '1') {
    env.DARA_EVAL_LOCAL_ENABLED = '1';
    for (const name of evaluationPaths) {
      if (typeof environment[name] === 'string' && environment[name].trim()) env[name] = environment[name];
    }
    if (environment.DARA_EVAL_DATASCI_RUNTIME === 'wsl-ubuntu-docker') {
      env.DARA_EVAL_DATASCI_RUNTIME = 'wsl-ubuntu-docker';
    }
    if (evaluationKeyNames.has(evaluationKey)) {
      env.DARA_EVAL_FORMAL_KEY_ENV = evaluationKey;
      if (environment[evaluationKey]) env[evaluationKey] = environment[evaluationKey];
    }
  }
  if (mac) env.LANG = 'en_US.UTF-8';
  env.PATH = mac ? '/usr/bin:/bin:/usr/sbin:/sbin' : [path.dirname(python), path.join(environment.SYSTEMROOT || 'C:\\Windows', 'System32')].join(path.delimiter);
  env.PYTHONPATH = [path.join(appRoot, 'src'), appRoot].join(path.delimiter);
  env.PYTHONNOUSERSITE = '1';
  env.PYTHONDONTWRITEBYTECODE = '1';
  env.PYTHONUTF8 = '1';
  return {
    invocation: { file: null, route: null },
    config: {
      managedLocal: true,
      python: { executable: python, cwd: appRoot, env, argv: [
        '-s', '-m', 'scripts.harness.desktop_local_runtime',
        '--postgres-dir', path.join(root, 'runtime', 'postgresql'),
        '--state-dir', path.join(folder, 'runtime'),
        '--web-dist', path.join(root, 'web-dist'),
      ] },
      userData,
      icon: mac ? undefined : path.join(root, 'DaraOS.ico'),
      hidden: Boolean(values.hidden),
      notifications: false,
    },
  };
}

function newLocalSession() {
  return randomBytes(32).toString('hex');
}

function localRequestHeaders(details, origin, token, topFrame) {
  if (!token || !localOriginFor(details.url, origin) || !trustedAppPage(topFrame?.url, origin)
      || details.frame !== topFrame || details.initiatorOrigin !== origin
      || !new URL(details.url).pathname.startsWith('/api/harness/')) return;
  const requestHeaders = { ...details.requestHeaders };
  for (const name of Object.keys(requestHeaders)) {
    if (name.toLowerCase() === 'authorization') delete requestHeaders[name];
  }
  requestHeaders.Authorization = 'Bearer ' + token;
  return requestHeaders;
}

module.exports = { desktopLaunch, localRequestHeaders, newLocalSession };
