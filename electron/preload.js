'use strict';

const { contextBridge, ipcRenderer } = require('electron');

// The panel is normal web content. This is the only bridge it gets, and every call is
// re-checked in the main process; nothing here can reach the filesystem or Node APIs.
contextBridge.exposeInMainWorld('edenDesktop', {
  isDesktop: true,
  setRpcEnabled(enabled) {
    ipcRenderer.send('rpc:enabled', !!enabled);
  },
  rpc(payload) {
    if (!payload || typeof payload !== 'object') return;
    ipcRenderer.send('rpc:activity', payload);
  },
  rpcStatus() {
    return ipcRenderer.invoke('rpc:status');
  },
});
