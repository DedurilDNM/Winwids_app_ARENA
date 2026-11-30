// AIDD for the desktop: one window onto the user's AIDD server (the same app as in the
// browser, at <server>/app/). Everything runs on the server; this shell only remembers
// the server's address and the window, draws native window buttons over the design's
// title bar, and opens outside links in the system browser.

const { app, BrowserWindow, Menu, ipcMain, net, shell } = require("electron");
const fs = require("node:fs");
const path = require("node:path");

const CONFIG = path.join(app.getPath("userData"), "config.json");
const SETUP = path.join(__dirname, "setup.html");
let win = null;

function readConfig() {
  try { return JSON.parse(fs.readFileSync(CONFIG, "utf8")); } catch { return {}; }
}
function writeConfig(patch) {
  const next = { ...readConfig(), ...patch };
  fs.mkdirSync(path.dirname(CONFIG), { recursive: true });
  fs.writeFileSync(CONFIG, JSON.stringify(next, null, 2));
  return next;
}

/** «aidd.example.com», «https://host/app/#/new» → «https://host» (no path, no slash). */
function normalize(input) {
  let s = String(input || "").trim();
  if (!s) throw new Error("empty");
  if (!/^https?:\/\//i.test(s)) s = `https://${s}`;
  const u = new URL(s);
  if (!["http:", "https:"].includes(u.protocol)) throw new Error("http or https only");
  return `${u.protocol}//${u.host}`;
}

const serverOrigin = () => readConfig().server || null;
const appUrl = (origin) => `${origin}/app/`;

function showSetup(reason = "") {
  win.loadFile(SETUP, { query: { reason, server: serverOrigin() || "" } });
}

function openApp() {
  const origin = serverOrigin();
  if (!origin) { showSetup(); return; }
  win.loadURL(appUrl(origin));
}

function createWindow() {
  const cfg = readConfig();
  const bounds = cfg.bounds || { width: 1280, height: 820 };
  win = new BrowserWindow({
    ...bounds,
    minWidth: 380,
    minHeight: 520,
    title: "AIDD",
    backgroundColor: "#181818",
    icon: path.join(__dirname, "icon.png"),
    titleBarStyle: "hidden",
    titleBarOverlay: process.platform === "darwin" ? undefined : { color: "#181818", symbolColor: "#9e9e9e", height: 32 },
    show: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      spellcheck: true,
    },
  });
  if (cfg.maximized) win.maximize();
  win.once("ready-to-show", () => win.show());

  const save = () => {
    if (!win || win.isDestroyed()) return;
    writeConfig({ maximized: win.isMaximized(), bounds: win.isMaximized() ? cfg.bounds : win.getBounds() });
  };
  win.on("close", save);

  // only the server's own pages (and the local setup page) load in the window
  const allowed = (url) => {
    if (url.startsWith("file:")) return url.startsWith(`file://${SETUP.replace(/\\/g, "/")}`) || url.includes("setup.html");
    const origin = serverOrigin();
    try { return Boolean(origin) && new URL(url).origin === origin; } catch { return false; }
  };
  const external = (url) => { if (/^https?:\/\//i.test(url)) shell.openExternal(url); };
  win.webContents.on("will-navigate", (e, url) => { if (!allowed(url)) { e.preventDefault(); external(url); } });
  win.webContents.setWindowOpenHandler(({ url }) => { external(url); return { action: "deny" }; });
  win.webContents.on("did-fail-load", (e, code, desc, url, isMainFrame) => {
    if (isMainFrame && code !== -3 && !String(url).startsWith("file:")) showSetup(desc || "unreachable");
  });
  win.webContents.on("page-title-updated", (e, title) => win.setTitle(title || "AIDD"));
  openApp();
}

ipcMain.handle("save-server", async (e, input) => {
  let origin;
  try { origin = normalize(input); } catch { return { ok: false, error: "bad-address" }; }
  try {
    const res = await net.fetch(`${origin}/health`, { cache: "no-store" });
    const data = await res.json().catch(() => null);
    if (!res.ok || data?.status !== "ok") return { ok: false, error: "not-aidd" };
  } catch {
    return { ok: false, error: "unreachable" };
  }
  writeConfig({ server: origin });
  win.loadURL(appUrl(origin));
  return { ok: true, origin };
});
ipcMain.handle("change-server", () => { showSetup(); return true; });
ipcMain.handle("retry", () => { openApp(); return true; });

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => { if (win) { if (win.isMinimized()) win.restore(); win.focus(); } });
  app.whenReady().then(() => {
    // no visible menu bar; the usual keys still work (copy/paste, zoom, reload, full screen)
    Menu.setApplicationMenu(Menu.buildFromTemplate([
      { role: "editMenu" },
      { label: "View", submenu: [{ role: "reload" }, { role: "forceReload" }, { role: "toggleDevTools" }, { type: "separator" },
        { role: "resetZoom" }, { role: "zoomIn" }, { role: "zoomOut" }, { type: "separator" }, { role: "togglefullscreen" }] },
      { role: "windowMenu" },
    ]));
    createWindow();
    app.on("activate", () => { if (BrowserWindow.getAllWindows().length === 0) createWindow(); });
  });
  app.on("window-all-closed", () => { if (process.platform !== "darwin") app.quit(); });
}
