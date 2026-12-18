'use strict';

const { contextBridge, ipcRenderer } = require('electron');

if (process.isMainFrame) {
  // Keep popups denied. Only a real click in the top-level app may open an external browser.
  const follow = (event) => {
    if (!event.isTrusted || event.defaultPrevented || event.button > 1) return;
    const anchor = event.target.closest?.('a[href][target="_blank"]');
    if (!anchor || anchor.protocol !== 'https:' || anchor.hasAttribute('download')) return;
    event.preventDefault();
    ipcRenderer.send('dara:open-public-link', anchor.href);
  };
  window.addEventListener('click', follow, true);
  window.addEventListener('auxclick', follow, true);
  contextBridge.exposeInMainWorld('daraDesktop', {
    credentialIsolation: process.argv.includes('--dara-credential-isolation'),
    macOS: process.platform === 'darwin',
    managedLocal: process.argv.includes('--dara-managed-local'),
    capabilities: () => ipcRenderer.invoke('dara:desktop-capabilities'),
    async pickEvaluationFolder(purpose) {
      try {
        return await ipcRenderer.invoke('dara:pick-evaluation-folder', purpose);
      } catch {
        throw new Error('无法选择评测目录。');
      }
    },
    login: (token, remember) => ipcRenderer.invoke('dara:session-login', token, remember),
    restore: () => ipcRenderer.invoke('dara:session-restore'),
    forget: () => ipcRenderer.invoke('dara:session-forget'),
    updates: {
      status: () => ipcRenderer.invoke('dara:update-status'),
      check: () => ipcRenderer.invoke('dara:update-check'),
      install: () => ipcRenderer.invoke('dara:update-install'),
      dismiss: () => ipcRenderer.invoke('dara:update-dismiss'),
      watch(listener) {
        const receive = (_event, value) => listener(value);
        ipcRenderer.on('dara:update-state', receive);
        return () => ipcRenderer.removeListener('dara:update-state', receive);
      },
    },
    notifyConversation({ conversationId, messageId } = {}) {
      if (typeof conversationId === 'string' && (messageId === undefined || typeof messageId === 'string')) {
        ipcRenderer.send('dara:conversation-notification', { conversationId, messageId });
      }
    },
  });
}
