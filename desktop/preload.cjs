'use strict';

const { contextBridge, ipcRenderer } = require('electron');

if (process.isMainFrame) {
  contextBridge.exposeInMainWorld('daraDesktop', {
    credentialIsolation: process.argv.includes('--dara-credential-isolation'),
    macOS: process.platform === 'darwin',
    managedLocal: process.argv.includes('--dara-managed-local'),
    capabilities: () => ipcRenderer.invoke('dara:desktop-capabilities'),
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
