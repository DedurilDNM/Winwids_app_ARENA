// AIDD — the app shell: session restore, the title bar, the sidebar (sessions grouped by
// repository), the user menu (Настройки · Язык · Выйти) and the hash router.

import { api, auth, refreshSession } from "./api.js";
import { lang, setLang, t } from "./i18n.js";
import { closeAll, menuOpen, mhead, mi, openMenu, sep } from "./menu.js";
import { $, $$, esc, ic, narrow, pref } from "./ui.js";
import { renderChat, renderNew } from "./views/session.js";
import { renderArtifacts, renderPlugins, renderSearch } from "./views/pages.js";
import { radarSeen, renderRadar } from "./views/radar.js";
import { renderSettings } from "./views/settings.js";
import { renderLogin } from "./views/login.js";

const root = document.getElementById("root");
const S = { me: null, chats: [], cleanup: null, chatTimer: 0, radarTimer: 0, chatListeners: new Set(), collapsed: pref.json("collapsed", {}), lastSettings: "keys" };
const desktop = window.aiddDesktop || null;
const shell = desktop || window.aiddAndroid || null; // the desktop or the Android app (both can change the server)
if (desktop) document.documentElement.classList.add("desktop", `desktop--${desktop.platform || "win32"}`);

// ------------------------------------------------------------------ boot

async function boot() {
  document.documentElement.lang = lang();
  if (!(await refreshSession())) { showLogin(); return; }
  try { S.me = await api.me(); } catch { showLogin(); return; }
  start();
}
auth.onLogout(() => showLogin());

function showLogin() {
  S.me = null;
  clearTimeout(S.chatTimer);
  clearTimeout(S.radarTimer);
  S.cleanup?.();
  S.cleanup = null;
  closeAll(false);
  renderLogin(root, { onLoggedIn: async () => { S.me = await api.me(); start(); }, rerender: () => showLogin() });
}

function start() {
  renderShell();
  loadChats();
  route();
  loadRadarBadge();
}

// ------------------------------------------------------------------ the radar's counter in the sidebar

const RADAR_BADGE_MS = 10 * 60 * 1000;
async function loadRadarBadge() {
  clearTimeout(S.radarTimer);
  if (!S.me) return;
  const el = $("#radar-badge");
  if (el && !location.hash.startsWith("#/radar") && !document.hidden) {
    try {
      const c = await api.radarBadge(radarSeen());
      const n = (c.news || 0) + (c.services || 0);
      el.textContent = n > 99 ? "99+" : String(n);
      el.hidden = !n;
      el.setAttribute("aria-label", t("новое: {n}", { n }));
    } catch { /* the next tick tries again */ }
  } else if (el && location.hash.startsWith("#/radar")) el.hidden = true;
  S.radarTimer = setTimeout(loadRadarBadge, RADAR_BADGE_MS);
}
window.addEventListener("aidd:radar-seen", () => { const el = $("#radar-badge"); if (el) el.hidden = true; });

// ------------------------------------------------------------------ shell

function renderShell() {
  const me = S.me || {};
  root.innerHTML = `<a class="skip" href="#main">${esc(t("Перейти к содержимому"))}</a>
  <div class="app${pref.get("sidebar") === "collapsed" ? " sidebar-collapsed" : ""}" id="app">
    <header class="titlebar">
      <div class="tb-left">
        <button class="ib" type="button" data-act="app-menu" aria-haspopup="menu" aria-expanded="false" aria-label="${esc(t("Меню приложения"))}" data-tip="${esc(t("Меню"))}">${ic("text-align-start")}</button>
        <button class="ib" type="button" data-act="toggle-sidebar" aria-label="${esc(t("Боковая панель"))}" data-tip="${esc(t("Боковая панель"))}" data-testid="toggle-sidebar">${ic("panel-left")}</button>
        <button class="ib hide-narrow" type="button" data-act="back" aria-label="${esc(t("Назад"))}" data-tip="${esc(t("Назад"))}">${ic("chevron-left")}</button>
        <button class="ib hide-narrow" type="button" data-act="forward" aria-label="${esc(t("Вперёд"))}" data-tip="${esc(t("Вперёд"))}">${ic("chevron-right")}</button>
      </div>
      <div class="tb-center"><span id="tb-title" data-testid="title"></span><span class="tb-acts" id="tb-acts"></span></div>
      <div class="tb-right">
        <button class="ib hide-narrow" type="button" data-act="lang" aria-haspopup="menu" aria-expanded="false" aria-label="${esc(t("Язык"))}" data-tip="${esc(t("Язык"))}">${ic("globe")}</button>
        <button class="ib only-narrow" type="button" data-act="new" aria-label="${esc(t("Новая сессия"))}" data-testid="new-top">${ic("plus")}</button>
        <span class="wc-space" aria-hidden="true"></span>
      </div>
    </header>
    <div class="body">
      <aside class="sidebar" id="sidebar" aria-label="${esc(t("Боковая панель"))}">
        <nav class="side-nav" aria-label="${esc(t("Основная навигация"))}">
          <button class="nav-item nav-item--primary" type="button" data-act="new" data-testid="new-chat">${ic("plus")}${esc(t("Новая сессия"))}</button>
          <button class="nav-item" type="button" data-go="#/search" data-route="search" data-tip="${esc(t("Поиск · Ctrl+K"))}">${ic("search")}${esc(t("Поиск"))}</button>
          <button class="nav-item" type="button" data-go="#/artifacts" data-route="artifacts">${ic("copy")}${esc(t("Артефакты"))}</button>
          <button class="nav-item" type="button" data-go="#/plugins" data-route="plugins">${ic("plug")}${esc(t("Плагины"))}</button>
          <button class="nav-item" type="button" data-go="#/radar/news" data-route="radar" data-testid="nav-radar">${ic("radar")}${esc(t("Радар"))}<span class="nav-badge" id="radar-badge" hidden></span></button>
          <button class="nav-item" type="button" data-act="more" aria-haspopup="menu" aria-expanded="false">${ic("ellipsis")}${esc(t("Ещё"))}</button>
        </nav>
        <div class="side-groups" id="groups" aria-label="${esc(t("Сессии по репозиториям"))}" data-testid="chat-list"></div>
        <div class="side-user">
          <button class="user-btn" id="user-btn" type="button" aria-haspopup="menu" aria-expanded="false" data-testid="user-btn">
            <span class="avatar" aria-hidden="true">${esc((me.email || "?").slice(0, 1).toUpperCase())}</span><span class="user-name">${esc(me.email || "")}</span>${ic("chevron-up", "icon--sm")}
          </button>
        </div>
      </aside>
      <div class="scrim" data-act="close-drawer" aria-hidden="true"></div>
      <main class="main" id="main" tabindex="-1"><div class="view" id="view"></div></main>
    </div>
  </div>`;
  $("#groups").addEventListener("click", (e) => {
    const g = e.target.closest("[data-group]");
    if (!g) return;
    S.collapsed[g.dataset.group] = !S.collapsed[g.dataset.group];
    pref.setJson("collapsed", S.collapsed);
    renderSidebar();
    $(`[data-group="${CSS.escape(g.dataset.group)}"]`)?.focus();
  });
  $("#user-btn").addEventListener("click", (e) => { const b = e.currentTarget; if (b.getAttribute("aria-expanded") === "true") closeAll(true); else userMenu(b); });
}

const drawer = (open) => $("#app")?.classList.toggle("drawer-open", open);

function setTitle(title, actsHtml = "", onClick = null) {
  const tt = $("#tb-title");
  if (!tt) return;
  tt.textContent = title || "";
  tt.title = title || "";
  const acts = $("#tb-acts");
  acts.innerHTML = actsHtml;
  acts.onclick = onClick;
  document.title = title ? `${title} — AIDD` : "AIDD";
}

// ------------------------------------------------------------------ sessions in the sidebar

async function loadChats() {
  clearTimeout(S.chatTimer);
  if (!S.me) return;
  try {
    S.chats = await api.listChats();
    renderSidebar();
    S.chatListeners.forEach((fn) => fn());
  } catch { /* the next tick tries again */ }
  const busy = S.chats.some((c) => c.status === "running");
  S.chatTimer = setTimeout(loadChats, busy ? 4000 : 15000);
}

function groupsOf(chats) {
  const groups = new Map();
  for (const c of chats) {
    const key = c.repo || "_none";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(c);
  }
  return [...groups.entries()];
}

function renderSidebar() {
  const box = $("#groups");
  if (!box) return;
  const st = box.scrollTop;
  const cur = location.hash.match(/^#\/chat\/(\d+)/)?.[1];
  if (!S.chats.length) {
    box.innerHTML = `<div class="side-empty muted">${esc(t("Сессий пока нет. Опишите задачу — агенты сделают её и покажут всё здесь."))}</div>`;
    return;
  }
  box.innerHTML = groupsOf(S.chats).map(([key, list]) => {
    const col = Boolean(S.collapsed[key]);
    const name = key === "_none" ? t("Без репозитория") : key.split("/")[1];
    return `<div class="group" data-collapsed="${col}"><button type="button" class="group-head" data-group="${esc(key)}" aria-expanded="${!col}" ${key !== "_none" ? `data-tip="${esc(key)}"` : ""}><span class="name">${esc(name)}</span>${ic("chevron-down", "icon--xs chev")}</button>`
      + `<div class="group-list">${list.map((c) => `<button type="button" class="chat-item" data-go="#/chat/${c.id}" ${String(c.id) === cur ? 'aria-current="page"' : ""} title="${esc(c.title)}" data-testid="chat-item"><span class="t">${esc(c.title)}</span>${c.status === "running" ? `<span class="run" aria-label="${esc(t("идёт ход"))}">${ic("loader-circle", "icon--sm spin")}</span>` : c.status === "failed" ? `<span class="run run--err" aria-label="${esc(t("ошибка"))}">${ic("circle-x", "icon--sm")}</span>` : ""}</button>`).join("")}</div></div>`;
  }).join("");
  box.scrollTop = st;
}

// ------------------------------------------------------------------ menus

const langSub = () => ({
  width: 180, label: t("Язык"),
  html: () => mi({ label: "Русский", radio: true, checked: lang() === "ru", cmd: "lang", arg: "ru" }) + mi({ label: "English", radio: true, checked: lang() === "en", cmd: "lang", arg: "en" }),
  onSelect: (c, a) => { changeLang(a); },
});

function changeLang(l) {
  if (l === lang()) return;
  setLang(l);
  rerender();
}

function rerender() {
  closeAll(false);
  if (!S.me) { showLogin(); return; }
  renderShell();
  renderSidebar();
  route();
}

function userMenu(anchor) {
  openMenu(anchor, mhead(S.me?.email || "")
    + mi({ icon: "settings", label: t("Настройки"), kbd: "Ctrl+,", cmd: "settings", testid: "menu-settings" })
    + mi({ icon: "globe", label: t("Язык"), sub: "lang", r: esc(lang() === "ru" ? "Русский" : "English"), testid: "menu-lang" })
    + (window.aiddAndroid ? mi({ icon: "server", label: t("Сменить сервер"), cmd: "server" }) : "") + sep
    + mi({ icon: "log-out", label: t("Выйти"), cmd: "logout", testid: "menu-logout" }), {
    placement: "top", align: "start", width: 240, label: t("Меню пользователя"),
    onSelect: (cmd) => {
      if (cmd === "settings") go(`#/settings/${S.lastSettings}`);
      if (cmd === "logout") auth.logout();
      if (cmd === "server") window.aiddAndroid.changeServer();
    },
    sub: { lang: langSub() },
  });
}

function appMenu(anchor) {
  openMenu(anchor, mi({ icon: "plus", label: t("Новая сессия"), kbd: "Ctrl+N", cmd: "new" })
    + mi({ icon: "search", label: t("Поиск"), kbd: "Ctrl+K", cmd: "search" })
    + mi({ icon: "settings", label: t("Настройки"), kbd: "Ctrl+,", cmd: "settings" })
    + mi({ icon: "panel-left", label: t("Боковая панель"), cmd: "sidebar" })
    + (shell ? sep + mi({ icon: "server", label: t("Сменить сервер"), cmd: "server" }) : "")
    + sep + mi({ icon: "log-out", label: t("Выйти"), cmd: "logout" }), {
    placement: "bottom", align: "start", width: 240, label: t("Меню приложения"),
    onSelect: (c) => {
      if (c === "new") go("#/new");
      if (c === "search") go("#/search");
      if (c === "settings") go(`#/settings/${S.lastSettings}`);
      if (c === "sidebar") toggleSidebar();
      if (c === "server") shell.changeServer();
      if (c === "logout") auth.logout();
    },
  });
}

function toggleSidebar() {
  if (narrow()) { drawer(!$("#app").classList.contains("drawer-open")); return; }
  const c = $("#app").classList.toggle("sidebar-collapsed");
  pref.set("sidebar", c ? "collapsed" : "open");
}

// ------------------------------------------------------------------ router

function go(hash) { if (location.hash === hash) route(); else location.hash = hash; }
addEventListener("hashchange", () => { if (S.me) route(); });

const ctx = {
  get me() { return S.me; },
  go,
  setTitle,
  refreshChats: () => loadChats(),
  chats: () => S.chats,
  onChats: (fn) => { S.chatListeners.add(fn); return () => S.chatListeners.delete(fn); },
  rerender: () => rerender(),
};

async function route() {
  closeAll(false);
  drawer(false);
  S.cleanup?.();
  S.cleanup = null;
  const [name = "new", arg] = (location.hash || "#/new").slice(2).split("/");
  $$(".nav-item[data-route]").forEach((n) => { if (n.dataset.route === name) n.setAttribute("aria-current", "page"); else n.removeAttribute("aria-current"); });
  renderSidebar();
  const view = $("#view");
  if (!view) return;
  view.replaceChildren();
  view.className = "view";
  let cleanup = null;
  if (name === "chat" && /^\d+$/.test(arg || "")) cleanup = await renderChat(view, ctx, Number(arg));
  else if (name === "search") cleanup = renderSearch(view, ctx);
  else if (name === "artifacts") cleanup = await renderArtifacts(view, ctx);
  else if (name === "plugins") cleanup = await renderPlugins(view, ctx, arg);
  else if (name === "radar") { $("#radar-badge")?.setAttribute("hidden", ""); cleanup = await renderRadar(view, ctx, arg); }
  else if (name === "settings") { S.lastSettings = arg || "keys"; cleanup = await renderSettings(view, ctx, arg); }
  else cleanup = await renderNew(view, ctx);
  S.cleanup = cleanup || null;
}

// ------------------------------------------------------------------ global actions

document.addEventListener("click", (e) => {
  const g = e.target.closest("[data-go]");
  if (g && !e.target.closest(".menu")) { e.preventDefault(); go(g.dataset.go); return; }
  const a = e.target.closest("[data-act]");
  if (!a) return;
  const act = a.dataset.act;
  if (["more", "app-menu", "lang"].includes(act) && a.getAttribute("aria-expanded") === "true") { closeAll(true); return; }
  if (act === "toggle-sidebar") toggleSidebar();
  if (act === "close-drawer") drawer(false);
  if (act === "back") history.back();
  if (act === "forward") history.forward();
  if (act === "new") go("#/new");
  if (act === "app-menu") appMenu(a);
  if (act === "lang") openMenu(a, langSub().html(), { placement: "bottom", align: "end", width: 180, label: t("Язык"), onSelect: (c, v) => changeLang(v) });
  if (act === "more") {
    openMenu(a, mi({ icon: "chevron-up", label: t("Свернуть все группы"), cmd: "collapse" }) + mi({ icon: "chevron-down", label: t("Развернуть все группы"), cmd: "expand" }) + sep + mi({ icon: "settings", label: t("Настройки"), kbd: "Ctrl+,", cmd: "settings" }), {
      placement: "right", width: 240, label: t("Ещё"),
      onSelect: (c) => {
        if (c === "collapse") { groupsOf(S.chats).forEach(([k]) => { S.collapsed[k] = true; }); pref.setJson("collapsed", S.collapsed); renderSidebar(); }
        if (c === "expand") { S.collapsed = {}; pref.setJson("collapsed", S.collapsed); renderSidebar(); }
        if (c === "settings") go(`#/settings/${S.lastSettings}`);
      },
    });
  }
});

document.addEventListener("keydown", (e) => {
  if (!S.me) return;
  const mod = e.ctrlKey || e.metaKey;
  if (mod && e.key.toLowerCase() === "k") { e.preventDefault(); go("#/search"); return; }
  if (mod && e.key === ",") { e.preventDefault(); go(`#/settings/${S.lastSettings}`); return; }
  if (mod && !e.shiftKey && e.key.toLowerCase() === "n" && desktop) { e.preventDefault(); go("#/new"); return; }
  if (e.key === "Escape" && !menuOpen() && $("#app")?.classList.contains("drawer-open")) drawer(false);
});

// notifications when a turn ends while the tab is in the background
let lastRunning = new Set();
const notify = () => {
  const now = new Set(S.chats.filter((c) => c.status === "running").map((c) => c.id));
  for (const id of lastRunning) {
    if (!now.has(id) && document.hidden && "Notification" in window && Notification.permission === "granted") {
      const c = S.chats.find((x) => x.id === id);
      try { new Notification("AIDD", { body: t("Ход завершён: {t}", { t: c?.title || "" }), icon: "icon-192.png" }); } catch { /* not allowed here */ }
    }
  }
  lastRunning = now;
};
S.chatListeners.add(notify);

// the connection to the server drops for a moment (Cloudflare 1033): requests wait and repeat
// by themselves (js/api.js); a banner says so, instead of errors
window.addEventListener("aidd:link", (e) => {
  let bar = document.getElementById("linkbar");
  if (!e.detail.down) { bar?.remove(); return; }
  if (!bar) {
    bar = document.createElement("div");
    bar.id = "linkbar";
    bar.className = "linkbar";
    bar.setAttribute("role", "status");
    document.body.appendChild(bar);
  }
  bar.innerHTML = `${ic("loader-circle", "spin")}<span>${esc(t("Связь с сервером восстанавливается…"))}</span>`;
});

if ("serviceWorker" in navigator && location.protocol.startsWith("http")) {
  navigator.serviceWorker.register("sw.js").catch(() => {});
}

boot();
