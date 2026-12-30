"use strict";
const {contextBridge, ipcRenderer} = require("electron");

contextBridge.exposeInMainWorld("newmaFiles", {
  open: () => ipcRenderer.invoke("choose-project"),
  pick: project => ipcRenderer.invoke("choose-file", project)
});
