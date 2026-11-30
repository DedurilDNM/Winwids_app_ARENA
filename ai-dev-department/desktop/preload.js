// What the pages in the window may ask of the desktop shell — nothing else (no Node, no files).
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("aiddDesktop", {
  platform: process.platform,
  saveServer: (address) => ipcRenderer.invoke("save-server", String(address || "")),
  changeServer: () => ipcRenderer.invoke("change-server"),
  retry: () => ipcRenderer.invoke("retry"),
});
