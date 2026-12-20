const { contextBridge, ipcRenderer } = require('electron')

const statusListeners = new Set()
const closeRequestListeners = new Set()

ipcRenderer.on('desktop:status', (_event, status) => {
  for (const listener of statusListeners) {
    try {
      listener(status)
    } catch {}
  }
})

ipcRenderer.on('desktop:request-close', () => {
  for (const listener of closeRequestListeners) {
    try {
      listener()
    } catch {}
  }
})

contextBridge.exposeInMainWorld('tripDesktop', Object.freeze({
  getStatus: () => ipcRenderer.invoke('desktop:get-status'),
  readConfiguration: () => ipcRenderer.invoke('desktop:configuration-read'),
  saveConfiguration: (...args) => ipcRenderer.invoke('desktop:configuration-save', ...args),
  setupProfile: (...args) => ipcRenderer.invoke('desktop:configuration-setup', ...args),
  openWorkspace: () => ipcRenderer.invoke('desktop:open-workspace'),
  exit: () => ipcRenderer.invoke('desktop:exit'),
  onStatus: (callback) => {
    if (typeof callback !== 'function') return () => {}
    statusListeners.add(callback)
    return () => statusListeners.delete(callback)
  },
  onCloseRequest: (callback) => {
    if (typeof callback !== 'function') return () => {}
    closeRequestListeners.add(callback)
    return () => closeRequestListeners.delete(callback)
  },
}))
