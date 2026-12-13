'use strict';

const { contextBridge, ipcRenderer } = require('electron');

if (process.isMainFrame) {
  contextBridge.exposeInMainWorld('daraDesktop', {
    credentialIsolation: process.argv.includes('--dara-credential-isolation'),
    managedLocal: process.argv.includes('--dara-managed-local'),
    capabilities: () => ipcRenderer.invoke('dara:desktop-capabilities'),
    login: (token, remember) => ipcRenderer.invoke('dara:session-login', token, remember),
    restore: () => ipcRenderer.invoke('dara:session-restore'),
    forget: () => ipcRenderer.invoke('dara:session-forget'),
    notifyConversation({ conversationId, messageId } = {}) {
      if (typeof conversationId === 'string' && (messageId === undefined || typeof messageId === 'string')) {
        ipcRenderer.send('dara:conversation-notification', { conversationId, messageId });
      }
    },
  });
}
