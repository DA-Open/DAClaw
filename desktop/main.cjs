'use strict';

const path = require('node:path');
const { app, BrowserWindow, ipcMain, Menu, Notification, safeStorage, session } = require('electron');
const { startBridge } = require('./bridge.cjs');
const { credentialStore, rememberBinding } = require('./credentials.cjs');
const { chatRoute, localOriginFor, parseLaunchArgs, readConfig, trustedAppPage } = require('./contract.cjs');

const retryUrl = 'dara-desktop-action://retry/';
const diagnosticUrl = 'data:text/html;charset=utf-8,' + encodeURIComponent([
  '<!doctype html><html lang="zh-CN"><meta charset="utf-8">',
  '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'">',
  '<title>本机连接未就绪</title><main><h1>本机连接未就绪</h1>',
  '<p>检查本机服务及网络，再重试连接。浏览器里的原入口仍可使用。</p>',
  '<p><a href="' + retryUrl + '">重新连接</a></p></main></html>',
].join(''));

const routeChannel = 'dara:conversation-notification';
const started = Date.now();
const launch = process.argv.slice(app.isPackaged ? 1 : 2);
let invocation;
let config;
try {
  invocation = parseLaunchArgs(launch);
  config = readConfig(invocation.file);
  app.setPath('userData', config.userData);
} catch {
  console.error('DaraOS 无法启动：请检查 --config 路径和本机启动配置。');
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
let quitting = false;
let queuedRoute = invocation.route;
let pageGeneration = 0;
const notices = new Map();
const remembered = new Set();
const credentials = credentialStore(config, safeStorage);
const isolation = process.platform === 'win32' && Boolean(rememberBinding(config));
const webPreferences = {
  contextIsolation: true,
  sandbox: true,
  nodeIntegration: false,
  nodeIntegrationInSubFrames: false,
  webSecurity: true,
  webviewTag: false,
  preload: path.join(__dirname, 'preload.cjs'),
  additionalArguments: isolation ? ['--dara-credential-isolation'] : [],
};

function smoke(event, detail = {}) {
  if (config.hidden) console.log(JSON.stringify({ event, elapsed_ms: Date.now() - started, ...detail }));
}

function focusWindow() {
  if (config.hidden || !window || window.isDestroyed()) return;
  if (window.isMinimized()) window.restore();
  window.show();
  window.focus();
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
    onReady(ownOrigin) {
      if (quitting) return;
      origin = ownOrigin;
      smoke('bridge_ready', { bridge_pid: bridge.pid });
      if (!queuedRoute) queuedRoute = '/';
      activateRoute();
    },
    onClose() {
      bridge = undefined;
      origin = undefined;
      pageGeneration++;
      offline();
    },
  });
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
  const parts = /^\/chat\/([A-Za-z0-9_-]{1,100})(?:\?message=([A-Za-z0-9_-]{1,100}))?$/.exec(data.route);
  if (parts) activateRoute(chatRoute({ conversationId: parts[1], messageId: parts[2] }));
  focusWindow();
});

app.whenReady().then(() => {
  app.setAppUserModelId('com.daraos.desktop');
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
  window = new BrowserWindow({
    title: 'DaraOS', width: 1280, height: 860, show: false, autoHideMenuBar: true,
    webPreferences,
  });
  Menu.setApplicationMenu(Menu.buildFromTemplate([{ label: 'DaraOS', submenu: [
    { label: '重新连接', accelerator: 'CmdOrCtrl+R', click: () => {
      if (origin) {
        if (window.webContents.getURL() === diagnosticUrl) activateRoute('/');
        else window.webContents.reload();
      } else connect();
    } },
    { role: 'quit', label: '退出' },
  ] }]));
  protect(window.webContents);
  window.on('closed', () => app.quit());
  window.webContents.on('did-finish-load', () => {
    if (localOriginFor(window.webContents.getURL(), origin)) smoke('desktop_page_loaded');
    focusWindow();
  });
  window.webContents.on('render-process-gone', offline);
  // A finite readiness deadline leads to the same reconnectable offline page.
  connect();
}).catch(() => {
  console.error('DaraOS 无法初始化本机窗口。');
  app.quit();
});

app.on('before-quit', (event) => {
  if (quitting || !bridge) return;
  quitting = true;
  event.preventDefault();
  for (const notice of notices.values()) notice.close();
  void bridge.stop().then(() => app.quit());
});
