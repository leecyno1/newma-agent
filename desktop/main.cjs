"use strict";
const {app, BrowserWindow, dialog, ipcMain, Menu, shell} = require("electron");
const {spawn, execFileSync} = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const readline = require("node:readline");

const test = process.env.NODE_ENV === "test" && process.env.NEWMA_BACKGROUND_SMOKE === "1";
const root = path.resolve(process.env.NEWMA_AGENT_DATA || path.join(os.homedir(), ".local/share/newma-agent"));
const website = "https://newma.uk/";
const admin = website + "admin-servers.html";
let win, service;
let quitting = false;
let closing = false;

function fail(text) {
  if (quitting) return;
  if (!test) dialog.showErrorBox("Newma", text);
  app.quit();
}

function show() {
  if (!win || win.isDestroyed() || test) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

function legacyId(bundle) {
  try {
    return execFileSync("/usr/bin/plutil", ["-extract", "CFBundleIdentifier", "raw",
      path.join(bundle, "Contents/Info.plist")], {encoding: "utf8", stdio: ["ignore", "pipe", "ignore"]}).trim();
  } catch {
    return "";
  }
}

async function openLegacy() {
  const id = "uk.newma.desktop";
  const paths = execFileSync("/bin/ps", ["-axo", "comm="], {encoding: "utf8"}).split("\n");
  const live = paths.find(p => p.endsWith(".app/Contents/MacOS/Newma") &&
    legacyId(path.resolve(p, "../../..")) === id);
  let bundle;
  if (live) {
    bundle = path.resolve(live, "../../..");
  } else {
    const choice = await dialog.showOpenDialog(win, {
      title: "选择已有的 Desk 桌面应用", properties: ["openFile"], filters: [{name: "应用", extensions: ["app"]}]
    });
    if (choice.canceled) return;
    bundle = choice.filePaths[0];
    if (legacyId(bundle) !== id) throw Error("请选择兼容的 Desk 应用");
  }
  if (await shell.openPath(bundle)) throw Error("无法打开 Desk");
}

async function navigate(url, origin) {
  if (url === website || url === admin) return shell.openExternal(url);
  if (url === origin + "/legacy") return openLegacy();
  const target = new URL(url);
  if (target.origin !== origin || !/^\/folder\/[0-9a-f]{32}$/.test(target.pathname)) return;
  const folder = path.join(root, path.basename(target.pathname));
  if (!fs.lstatSync(folder).isDirectory()) throw Error("目录已变更");
  if (await shell.openPath(folder)) throw Error("无法打开项目文件夹");
}

function warn() {
  if (win && !test) dialog.showMessageBox(win, {message: "打开失败，请核对应用或目录。"});
}

function installPicker(contents, origin, lines) {
  let choosing = false;
  function request(message) {
    return new Promise((resolve, reject) => {
      const closed = () => reject(Error("本机工作台已停止"));
      lines.once("close", closed);
      lines.once("line", line => {
        lines.off("close", closed);
        try {
          resolve(JSON.parse(line));
        } catch {
          reject(Error("本机响应异常"));
        }
      });
      service.stdin.write(JSON.stringify(message) + "\n");
    });
  }

  async function choose(event, project) {
    if (choosing || event.sender !== contents || event.senderFrame !== contents.mainFrame ||
        new URL(contents.getURL()).origin !== origin) return {error: "无法使用文件选择器"};
    choosing = true;
    try {
      const options = {title: "打开已有项目文件夹", properties: ["openDirectory", "noResolveAliases"]};
      if (project !== null) {
        if (typeof project !== "string" || !/^[0-9a-f]{32}$/.test(project)) return {error: "项目无效"};
        const folder = await request({action: "folder", project});
        if (folder.error) return folder;
        options.defaultPath = folder.path;
        options.title = "选择项目内要编辑的 UTF-8 文件";
        options.properties = ["openFile", "noResolveAliases"];
      }
      const choice = await dialog.showOpenDialog(win, options);
      if (choice.canceled || !choice.filePaths.length) return {};
      return await request({action: project === null ? "open" : "pick", project, path: choice.filePaths[0]});
    } catch {
      return {error: "无法读取所选项目，请检查工作台连接与权限"};
    } finally {
      choosing = false;
    }
  }
  ipcMain.handle("choose-project", event => choose(event, null));
  ipcMain.handle("choose-file", (event, project) => choose(event, project));
}

function workspace(link, lines) {
  const origin = new URL(link).origin;
  win = new BrowserWindow({
    width: 1460, height: 910, minWidth: 1100, minHeight: 680, show: false,
    focusable: !test, backgroundColor: "#fbfbf6", title: "Newma",
    webPreferences: {preload: path.join(__dirname, "desktop/preload.cjs"), sandbox: true, contextIsolation: true, nodeIntegration: false,
      webviewTag: false, backgroundThrottling: !test, partition: "newma-local"}
  });
  const contents = win.webContents;
  installPicker(contents, origin, lines);
  contents.session.setPermissionRequestHandler((_wc, _permission, callback) => callback(false));
  contents.session.setPermissionCheckHandler(() => false);
  contents.setWindowOpenHandler(({url}) => {
    navigate(url, origin).catch(warn);
    return {action: "deny"};
  });
  contents.on("will-navigate", event => event.preventDefault());
  contents.on("will-attach-webview", event => event.preventDefault());
  win.once("ready-to-show", show);
  win.on("closed", () => app.quit());
  win.loadURL(link).catch(() => fail("本机工作台载入失败，请重新打开应用。"));
}

function start() {
  if (test) app.setActivationPolicy("prohibited");
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    {role: "appMenu"}, {role: "editMenu"}, {role: "windowMenu"},
    {label: "工作区", submenu: [
      {label: "Desk 与旧工作区", click: () => openLegacy().catch(warn)},
      {label: "官网", click: () => shell.openExternal(website).catch(warn)},
      {label: "管理后台", click: () => shell.openExternal(admin).catch(warn)}
    ]}
  ]));
  const dirs = ["/opt/homebrew/bin", "/usr/local/bin", path.join(os.homedir(), ".local/bin"),
    process.env.PATH, "/usr/bin", "/bin"].filter(Boolean);
  const script = path.join(__dirname, "app", "server.py");
  service = spawn("python3", ["-E", "-s", "-B", script, "--desktop", "--data", root, "--port", "0"],
    {env: {...process.env, PATH: dirs.join(":")}, stdio: ["pipe", "pipe", "ignore"]});
  const startup = setTimeout(() => fail("启动超时，请检查 Python 和本机数据目录。"), 30000);
  const lines = readline.createInterface({input: service.stdout});
  lines.once("line", line => {
    clearTimeout(startup);
    if (!/^http:\/\/127\.0\.0\.1:\d{1,5}\/#[\w-]{43}$/.test(line)) return fail("启动响应异常。");
    if (!quitting) workspace(line, lines);
  });
  service.on("error", () => fail("请准备 Python 3.9 或更高版本。"));
  service.on("close", () => {
    clearTimeout(startup);
    service = null;
    if (closing) app.quit();
    else fail("本机服务已停止，请检查 Python 环境或该数据目录是否已由另一个工作台打开。");
  });
}

app.setName("Newma");
if (!app.commandLine.hasSwitch("user-data-dir")) {
  const profile = path.join(app.getPath("appData"), "newma-agent");
  fs.mkdirSync(profile, {recursive: true, mode: 0o700});
  app.setPath("userData", profile);
  app.setPath("sessionData", profile);
}
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", show);
  app.on("activate", show);
  app.on("before-quit", event => {
    quitting = true;
    if (!service) return;
    event.preventDefault();
    if (closing) return;
    closing = true;
    service.stdin.end();
    setTimeout(() => service?.kill("SIGTERM"), 6500).unref();
  });
  app.whenReady().then(start).catch(() => fail("桌面初始化失败。"));
}
