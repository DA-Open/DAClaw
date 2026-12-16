'use strict';

const path = require('node:path');
const { app, BrowserWindow, dialog, ipcMain, Menu, Notification, safeStorage, session, shell } = require('electron');
const { startBridge } = require('./bridge.cjs');
const { credentialStore, rememberBinding } = require('./credentials.cjs');
const { externalPage, chatRoute, localOriginFor, parseChatRoute, trustedAppPage } = require('./contract.cjs');
const { desktopLaunch, localRequestHeaders } = require('./local-runtime.cjs');
const { evaluationFolderTitle, registerEvaluationFolder } = require('./evaluation-folder.cjs');
const { createUpdater, loadUpdateSettings, releasePin, UpdateError } = require('./updates.cjs');
const { createUpdateUi } = require('./update-ui.cjs');
const { makeUpdateStage, prepareInstaller } = require('./update-windows.cjs');

const retryUrl = 'dara-desktop-action://retry/';
const startupFailure = {
  state: '未能初始化本机用户状态。请检查安装是否完整、用户数据目录是否可写，然后重试。',
  database: '未能打开本机数据库。请检查磁盘空间与安装完整性，然后重试。',
  database_path: '本机数据库无法使用当前安装或用户数据路径，也未找到可用的私有临时目录。请检查 Windows 临时目录权限，或将 TEMP 设为使用 ASCII 路径的可写本机 NTFS 目录后重启。现有数据保留在原处。',
  migration: '未能升级本机数据库。请保留原有数据，核对安装版本后再重试。',
  services: '本机服务已停止。请重试启动。',
};

function diagnosticPage(message) {
  return 'data:text/html;charset=utf-8,' + encodeURIComponent([
    '<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'">',
    '<title>本机连接未就绪</title><main><h1>本机连接未就绪</h1>',
    '<p>' + message + '</p>',
    '<p><a href="' + retryUrl + '">重新连接</a></p></main></html>',
  ].join(''));
}

let diagnosticUrl = diagnosticPage('检查本机服务及网络，再重试连接。浏览器里的原入口仍可使用。');

const routeChannel = 'dara:conversation-notification';
const started = Date.now();
const launch = process.argv.slice(app.isPackaged ? 1 : 2);
let invocation;
let config;
try {
  ({ invocation, config } = desktopLaunch(launch, {
    packaged: app.isPackaged, executable: process.execPath,
    localAppData: process.platform === 'darwin' ? app.getPath('appData') : process.env.LOCALAPPDATA,
    resourcesPath: process.resourcesPath, environment: process.env,
  }));
  app.setPath('userData', config.userData);
} catch {
  console.error('DaraOS 无法启动：请检查本机启动选项。');
  app.exit(2);
  return;
}

if (!app.requestSingleInstanceLock({ file: invocation.file, route: invocation.route })) {
  app.exit(0);
  return;
}

let bridge;
let window;
let origin;
let localSession;
let quitting = false;
let permitQuit = false;
let firstFramePainted = false;
let bridgePageLoaded = false;
let queuedRoute = invocation.route;
let pageGeneration = 0;
let evaluationPageGeneration = 0;
let evaluationPickerOpen = false;
const notices = new Map();
const remembered = new Set();
const credentials = credentialStore(config, safeStorage);
const isolation = process.platform === 'win32' && Boolean(rememberBinding(config));
const updateSettings = loadUpdateSettings(__dirname, app.getVersion(), app.isPackaged && process.platform === 'win32');
const updatePin = updateSettings.trust ? releasePin(config.userData, updateSettings.trust) : undefined;
const updateUi = createUpdateUi({
  updater: createUpdater(updateSettings, { makeStage: () => makeUpdateStage(config.userData), pin: updatePin }),
  initial: {
    status: process.env.DARA_UPDATE_FAILED === '1' ? 'handoff' : updateSettings.status,
    currentVersion: updateSettings.currentVersion,
  },
  startInstaller: quitForInstaller,
  onState: (value) => {
    if (window && !window.isDestroyed() && trustedAppPage(window.webContents.getURL(), origin)) {
      window.webContents.send('dara:update-state', value);
    }
    smoke('desktop_update_state', { state: value.status, current: value.currentVersion, offered: value.version });
  },
});
const webPreferences = {
  contextIsolation: true,
  sandbox: true,
  nodeIntegration: false,
  nodeIntegrationInSubFrames: false,
  webSecurity: true,
  webviewTag: false,
  preload: path.join(__dirname, 'preload.cjs'),
  additionalArguments: config.managedLocal ? ['--dara-managed-local'] : isolation ? ['--dara-credential-isolation'] : [],
};

function smoke(event, detail = {}) {
  if (config.hidden) console.log(JSON.stringify({ event, elapsed_ms: Date.now() - started, ...detail }));
}

function focusWindow() {
  if (!firstFramePainted || config.hidden || !window || window.isDestroyed()) return;
  if (window.isMinimized()) window.restore();
  if (!window.isVisible()) window.show();
  window.focus();
}

function setDesktopMenu() {
  const template = [{ label: 'DaraOS', submenu: [
    { label: '重新连接', accelerator: 'CmdOrCtrl+R', click: () => {
      if (origin) {
        if (window.webContents.getURL() === diagnosticUrl) activateRoute('/');
        else window.webContents.reload();
      } else connect();
    } },
    { type: 'separator' },
    { role: 'quit', label: '退出' },
  ] }];
  if (process.platform === 'darwin') {
    template.push({ role: 'editMenu', label: '编辑' }, { role: 'windowMenu', label: '窗口' });
  }
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function canCheckForUpdate() {
  return firstFramePainted && !quitting && bridge && bridgePageLoaded;
}

async function quitForInstaller(download) {
  if (!canCheckForUpdate()) throw new UpdateError('handoff');
  const installer = await prepareInstaller(download, { launch, currentVersion: app.getVersion() });
  if (!canCheckForUpdate()) {
    installer.abort();
    throw new UpdateError('handoff');
  }
  quitting = true;
  for (const notice of notices.values()) notice.close();
  notices.clear();
  try {
    const runningBridge = bridge;
    if (runningBridge && !await runningBridge.stop()) throw new UpdateError('handoff');
    await installer.arm();
  } catch (problem) {
    installer.abort();
    quitting = false;
    connect();
    throw problem;
  }
  permitQuit = true;
  app.quit();
}

function activateRoute(route) {
  if (route) queuedRoute = route;
  if (!origin || !queuedRoute || !window || quitting || window.isDestroyed()) return;
  const target = queuedRoute;
  queuedRoute = null;
  const generation = ++pageGeneration;
  void window.loadURL(origin + target).catch(() => {
    if (pageGeneration === generation) {
      queuedRoute = target;
      offline();
    }
  });
}

function offline() {
  if (!window || quitting || window.isDestroyed() || window.webContents.getURL() === diagnosticUrl) return;
  for (const child of BrowserWindow.getAllWindows()) {
    if (child !== window) child.destroy();
  }
  for (const notice of notices.values()) notice.close();
  notices.clear();
  void window.loadURL(diagnosticUrl).catch(() => {});
  smoke('desktop_offline');
}

function connect() {
  if (bridge || quitting) return;
  bridge = startBridge(config, {
    onReady(ownOrigin, token) {
      if (quitting) return;
      origin = ownOrigin;
      localSession = token;
      smoke('bridge_ready', { bridge_pid: bridge.pid });
      if (!queuedRoute) queuedRoute = '/';
      activateRoute();
    },
    onClose(phase) {
      bridge = undefined;
      bridgePageLoaded = false;
      origin = undefined;
      localSession = undefined;
      if (phase) diagnosticUrl = diagnosticPage(startupFailure[phase]);
      if (phase && !quitting) smoke('managed_runtime_stopped', { phase });
      pageGeneration++;
      offline();
      setDesktopMenu();
    },
  });
  setDesktopMenu();
}

function protect(contents) {
  function navigation(event) {
    if (event.url === retryUrl && contents === window?.webContents && contents.getURL() === diagnosticUrl) {
      event.preventDefault();
      if (origin) {
        queuedRoute ||= '/';
        activateRoute();
      } else {
        connect();
      }
      return;
    }
    if (event.isMainFrame ? trustedAppPage(event.url, origin) : localOriginFor(event.url, origin)) return;
    if (!event.isMainFrame && ['about:blank', 'about:srcdoc'].includes(event.url)) return;
    const url = event.url;
    if (!event.isMainFrame && url.startsWith('blob:') && localOriginFor(url.slice(5), origin)) return;
    event.preventDefault();
  }
  contents.on('will-frame-navigate', navigation);
  contents.on('will-redirect', navigation);
  contents.on('will-attach-webview', (event) => event.preventDefault());
  contents.setWindowOpenHandler(({ url, disposition }) => {
    // The existing conversation popup creates an empty same-origin document first.
    if ((!trustedAppPage(url, origin) && url !== 'about:blank')
        || !['new-window', 'foreground-tab', 'background-tab'].includes(disposition)) return { action: 'deny' };
    return { action: 'allow', overrideBrowserWindowOptions: {
      show: !config.hidden,
      autoHideMenuBar: true,
      webPreferences,
    } };
  });
  contents.on('did-create-window', (popup) => protect(popup.webContents));
}

const isLocalTopFrame = (event) => (
  origin && !quitting && event.senderFrame && event.senderFrame === event.sender.mainFrame
  && trustedAppPage(event.senderFrame.url, origin) && BrowserWindow.fromWebContents(event.sender)
);
ipcMain.on('dara:open-public-link', (event, href) => {
  if (!isLocalTopFrame(event)) return;
  const url = externalPage(href);
  if (url) void shell.openExternal(url).catch(() => {});
});
for (const method of ['status', 'check', 'install', 'dismiss']) {
  ipcMain.handle('dara:update-' + method, (event, ...args) => {
    if (args.length || !window || event.sender !== window.webContents || !isLocalTopFrame(event)
        || (method !== 'status' && !canCheckForUpdate())) throw new UpdateError('handoff');
    return updateUi[method]();
  });
}

ipcMain.handle('dara:pick-evaluation-folder', async (event, purpose, ...extra) => {
  let ownsPicker = false;
  try {
    const title = evaluationFolderTitle(purpose);
    const parent = window;
    const frame = event.senderFrame;
    const ownBridge = bridge;
    const ownOrigin = origin;
    const token = localSession;
    const generation = evaluationPageGeneration;
    const frameUrl = frame?.url;
    const current = () => (
      app.isPackaged && invocation.file === null && config.managedLocal === true && !config.hidden
      && !quitting && firstFramePainted && bridgePageLoaded && ownBridge && bridge === ownBridge
      && ownOrigin && origin === ownOrigin && token && localSession === token
      && window === parent && parent && !parent.isDestroyed() && event.sender === parent.webContents
      && frame && frame === parent.webContents.mainFrame && frame.url === frameUrl
      && trustedAppPage(frameUrl, ownOrigin) && generation === evaluationPageGeneration
      && !parent.webContents.isLoadingMainFrame()
    );
    if (extra.length || !title || evaluationPickerOpen || !current()
        || !parent.isVisible() || parent.isMinimized() || !parent.isFocused()) throw new Error();

    evaluationPickerOpen = true;
    ownsPicker = true;
    const choice = await dialog.showOpenDialog(parent, { title, properties: ['openDirectory'] });
    if (!current()) throw new Error();
    if (choice.canceled === true) return null;
    if (choice.canceled !== false || choice.filePaths?.length !== 1) throw new Error();
    const result = await registerEvaluationFolder(ownOrigin, token, purpose, choice.filePaths[0]);
    if (!current()) throw new Error();
    return result;
  } catch {
    throw new Error('无法选择评测目录。');
  } finally {
    if (ownsPicker) evaluationPickerOpen = false;
  }
});

ipcMain.handle('dara:desktop-capabilities', async (event) => ({
  remember: Boolean(isLocalTopFrame(event) && await credentials.supported()),
  notifications: Boolean(isLocalTopFrame(event) && !config.hidden && config.notifications),
}));
ipcMain.handle('dara:session-login', (event, token, remember) => (
  isLocalTopFrame(event) && isolation ? credentials.login(token, remember) : false
));
ipcMain.handle('dara:session-restore', (event) => (
  isLocalTopFrame(event) && isolation ? credentials.restore() : null
));
ipcMain.handle('dara:session-forget', async (event) => {
  if (!isLocalTopFrame(event) || !isolation) return;
  await credentials.forget();
  for (const popup of BrowserWindow.getAllWindows()) {
    if (popup !== window && popup.webContents !== event.sender) popup.destroy();
  }
  if (window && !window.isDestroyed() && window.webContents !== event.sender) window.webContents.reload();
});

ipcMain.on(routeChannel, (event, destination) => {
  if (config.hidden || !config.notifications || !window || window.isDestroyed()
      || event.sender !== window.webContents || !isLocalTopFrame(event) || !Notification.isSupported()) return;
  const route = chatRoute(destination);
  if (!route || notices.size >= 16 || remembered.has(route)) return;
  if (remembered.size >= 256) remembered.delete(remembered.values().next().value);
  remembered.add(route);
  const notification = new Notification({
    title: 'DaraOS', body: '原会话有新消息。', silent: true,
  });
  notices.set(route, notification);
  notification.once('close', () => notices.delete(route));
  notification.once('failed', () => {
    notices.delete(route);
    remembered.delete(route);
  });
  notification.once('click', () => {
    notices.delete(route);
    activateRoute(route);
    focusWindow();
  });
  notification.show();
});

app.on('second-instance', (_event, _argv, _cwd, data) => {
  if (data?.file !== invocation.file) return;
  // Do not permit the second process to pass a navigation URL.
  const route = parseChatRoute(data.route);
  if (route) activateRoute(route);
  focusWindow();
});

app.whenReady().then(() => {
  if (process.platform === 'win32') app.setAppUserModelId(config.managedLocal ? 'org.daopen.daraos.desktop' : 'com.daraos.desktop');
  const allowedWebPermission = (permission, requestingUrl) => (
    permission === 'clipboard-sanitized-write' && localOriginFor(requestingUrl, origin)
  );
  session.defaultSession.setPermissionCheckHandler((_contents, permission, requestingOrigin) => (
    allowedWebPermission(permission, requestingOrigin)
  ));
  session.defaultSession.setPermissionRequestHandler((_contents, permission, callback, details) => {
    callback(details.isMainFrame && allowedWebPermission(permission, details.requestingUrl));
  });
  session.defaultSession.webRequest.onBeforeRequest(({ url, resourceType }, callback) => {
    const ownBlob = url.startsWith('blob:') && localOriginFor(url.slice(5), origin);
    const internalDocument = url === diagnosticUrl || url === 'about:blank' || url === 'about:srcdoc';
    const embeddedImage = resourceType === 'image' && url.startsWith('data:image/');
    const requestedApp = resourceType === 'mainFrame' ? trustedAppPage(url, origin) : localOriginFor(url, origin);
    callback({ cancel: !(requestedApp || internalDocument || (resourceType !== 'mainFrame' && (ownBlob || embeddedImage))) });
  });
  if (config.managedLocal) {
    session.defaultSession.webRequest.onBeforeSendHeaders((details, callback) => {
      const top = details.webContents && BrowserWindow.fromWebContents(details.webContents)?.webContents.mainFrame;
      callback({ requestHeaders: localRequestHeaders(details, origin, localSession, top) });
    });
    if (config.hidden) {
      session.defaultSession.webRequest.onCompleted((details) => {
        if (details.statusCode === 200 && details.url === origin + '/api/harness/me/session') {
          smoke('desktop_account_loaded');
        }
      });
    }
  }
  window = new BrowserWindow({
    title: 'DaraOS', width: 1280, height: 860, show: false,
    icon: config.icon, webPreferences,
  });
  setDesktopMenu();
  protect(window.webContents);
  window.on('close', (event) => {
    if (quitting && !permitQuit) event.preventDefault();
  });
  window.on('closed', () => app.quit());
  window.once('ready-to-show', () => {
    firstFramePainted = true;
    smoke('desktop_first_frame');
    focusWindow();
  });
  window.webContents.on('did-finish-load', () => {
    if (trustedAppPage(window.webContents.getURL(), origin)) {
      bridgePageLoaded = true;
      smoke('desktop_page_loaded');
    }
    focusWindow();
  });
  window.webContents.on('did-start-navigation', (event, _url, _inPlace, mainFrame) => {
    if (mainFrame ?? event.isMainFrame) evaluationPageGeneration++;
  });
  window.webContents.on('did-navigate-in-page', (event, _url, mainFrame) => {
    if (mainFrame ?? event.isMainFrame) evaluationPageGeneration++;
  });
  window.webContents.on('render-process-gone', () => {
    evaluationPageGeneration++;
    offline();
  });
  // A finite readiness deadline leads to the same reconnectable offline page.
  connect();
}).catch(() => {
  console.error('DaraOS 无法初始化本机窗口。');
  app.quit();
});

app.on('before-quit', (event) => {
  if (permitQuit || (!quitting && !bridge)) return;
  event.preventDefault();
  if (quitting) return;
  quitting = true;
  for (const notice of notices.values()) notice.close();
  void bridge.stop().then(() => {
    permitQuit = true;
    app.quit();
  });
});

if (process.platform === 'darwin') {
  process.on('SIGTERM', () => app.quit());
  app.on('activate', focusWindow);
}
