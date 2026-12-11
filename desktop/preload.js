const { contextBridge, ipcRenderer } = require("electron");
contextBridge.exposeInMainWorld("styxPlatform", process.platform);
contextBridge.exposeInMainWorld("styxWindow", {
  close: () => ipcRenderer.invoke("styx-window-close"),
  minimize: () => ipcRenderer.invoke("styx-window-minimize"),
  maximize: () => ipcRenderer.invoke("styx-window-maximize"),
});
