// API client for the AIDD server (same origin).
//
// Tokens: the access token lives only in memory; the refresh token is kept in
// localStorage («remember me») or sessionStorage and is exchanged for a new pair
// on page load and whenever a request returns 401.

import { t } from "./i18n.js";

const REFRESH_KEY = "aidd.refresh";

export class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `HTTP ${status}`);
    this.status = status; // 0 = network error
    this.detail = detail;
  }
}

function formatDetail(detail) {
  if (detail == null) return null;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((d) => {
      if (d && typeof d === "object") {
        const loc = (d.loc || []).filter((x) => x !== "body").join(".");
        return loc ? `${loc}: ${d.msg}` : d.msg;
      }
      return String(d);
    }).join("; ");
  }
  return JSON.stringify(detail);
}

function store(kind) {
  try {
    const s = kind === "local" ? window.localStorage : window.sessionStorage;
    s.setItem("__aidd", "1");
    s.removeItem("__aidd");
    return s;
  } catch {
    return null;
  }
}

let accessToken = null;
let refreshInFlight = null;
const listeners = new Set();

export const auth = {
  get loggedIn() { return Boolean(accessToken); },
  onLogout(fn) { listeners.add(fn); },
  refreshToken() { return store("session")?.getItem(REFRESH_KEY) || store("local")?.getItem(REFRESH_KEY) || null; },
  save(data, remember) {
    accessToken = data.access_token;
    const keep = remember ?? Boolean(store("local")?.getItem(REFRESH_KEY));
    store("local")?.removeItem(REFRESH_KEY);
    store("session")?.removeItem(REFRESH_KEY);
    store(keep ? "local" : "session")?.setItem(REFRESH_KEY, data.refresh_token);
  },
  clear() {
    accessToken = null;
    store("local")?.removeItem(REFRESH_KEY);
    store("session")?.removeItem(REFRESH_KEY);
  },
  logout() {
    this.clear();
    listeners.forEach((fn) => fn());
  },
};

// Cloudflare answers 530 (its «Error 1033») while the tunnel to the server reconnects — the
// request never reached the server, so it is safe to send again; 52x: the server did not
// answer — only reads are repeated. A short blip then goes unnoticed; a banner shows a longer one.
const WAIT = [1, 2, 3, 5, 8, 10];
const RETRY_ANY = new Set([530]);
const RETRY_READ = new Set([502, 503, 504, 520, 521, 522, 523, 524]);
let linkDown = false;
const setLink = (down) => { if (down !== linkDown) { linkDown = down; window.dispatchEvent(new CustomEvent("aidd:link", { detail: { down } })); } };

async function send(method, path, body, token, extra = null) {
  const headers = { ...(extra || {}) };
  const form = typeof FormData !== "undefined" && body instanceof FormData;
  if (body !== undefined && !form) headers["Content-Type"] = "application/json";
  if (token) headers.Authorization = `Bearer ${token}`;
  const read = method === "GET" || method === "HEAD";
  for (let attempt = 0; ; attempt++) {
    let res = null;
    try {
      res = await fetch(path, {
        method, headers, cache: "no-store",
        body: body === undefined ? undefined : form ? body : JSON.stringify(body),
      });
    } catch {
      res = null; // no answer at all (offline, the connection dropped)
    }
    const again = res ? RETRY_ANY.has(res.status) || (read && RETRY_READ.has(res.status)) : read;
    if (!again || attempt >= WAIT.length) {
      if (res && !again) setLink(false);
      if (!res) throw new ApiError(0, t("Нет связи с сервером"));
      return res;
    }
    setLink(true);
    await new Promise((r) => setTimeout(r, WAIT[attempt] * 1000));
  }
}

async function readError(res) {
  let detail = null;
  try {
    const data = await res.json();
    detail = formatDetail(data && typeof data === "object" && "detail" in data ? data.detail : data);
  } catch {
    detail = null;
  }
  if (res.status === 429) detail = t("Слишком много попыток, подождите минуту");
  return new ApiError(res.status, detail || t("Ошибка сервера (HTTP {n})", { n: res.status }));
}

/** Exchange the stored refresh token for a new pair. Concurrent callers share one request. */
export function refreshSession() {
  const rt = auth.refreshToken();
  if (!rt) return Promise.resolve(false);
  if (!refreshInFlight) {
    refreshInFlight = (async () => {
      try {
        const res = await send("POST", "/api/auth/refresh", { refresh_token: rt });
        if (!res.ok) {
          if (res.status === 401) auth.clear();
          return false;
        }
        auth.save(await res.json());
        return true;
      } catch {
        return false; // network error: keep the refresh token for a later retry
      } finally {
        refreshInFlight = null;
      }
    })();
  }
  return refreshInFlight;
}

export async function request(method, path, body, { authRequired = true, raw = false, headers = null } = {}) {
  let res = await send(method, path, body, authRequired ? accessToken : null, headers);
  if (authRequired && res.status === 401) {
    if (await refreshSession()) {
      res = await send(method, path, body, accessToken, headers);
    } else {
      auth.logout();
      throw new ApiError(401, t("Сессия истекла, войдите снова"));
    }
  }
  if (res.status === 304) return null; // «not modified» (a request with If-None-Match)
  if (!res.ok) throw await readError(res);
  if (raw) return res;
  if (res.status === 204) return null;
  const text = await res.text();
  return text ? JSON.parse(text) : null;
}

function withFiles(data, files) {
  if (!files || !files.length) return data;
  const form = new FormData();
  for (const [k, v] of Object.entries(data)) if (v !== null && v !== undefined) form.append(k, v);
  for (const f of files) form.append("files", f, f.name);
  return form;
}

const q = encodeURIComponent;

export const api = {
  async login(email, password, remember) {
    const data = await request("POST", "/api/auth/login", { email, password }, { authRequired: false });
    auth.save(data, remember);
    return data;
  },
  async register(email, password, inviteCode, remember) {
    const data = await request("POST", "/api/auth/register", { email, password, invite_code: inviteCode }, { authRequired: false });
    auth.save(data, remember);
    return data;
  },
  me: () => request("GET", "/api/auth/me"),

  githubStatus: () => request("GET", "/api/github"),
  githubConnect: (token) => request("PUT", "/api/github", { token }),
  githubDisconnect: () => request("DELETE", "/api/github"),
  githubRepos: () => request("GET", "/api/github/repos"),
  githubBranches: (repo) => request("GET", `/api/github/branches?repo=${q(repo)}`),
  githubRepoCheck: (repo) => request("GET", `/api/github/repo-check?repo=${q(repo)}`),

  listChats: () => request("GET", "/api/chats"),
  listArtifacts: () => request("GET", "/api/chats/artifacts"),
  createChat: (data, files) => request("POST", "/api/chats", withFiles(data, files)),
  getChat: (id) => request("GET", `/api/chats/${id}`),
  sendChatMessage: (id, data, files) => request("POST", `/api/chats/${id}/messages`, withFiles(data, files)),
  chatFileBlob: async (id, path) => (await request("GET", `/api/chats/${id}/file?path=${q(path)}`, undefined, { raw: true })).blob(),
  chatPreview: (id, path) => request("GET", `/api/chats/${id}/preview?path=${q(path)}`),
  chatLink: async (id, path) => (await request("POST", `/api/chats/${id}/link`, { path })).url,
  openChatPr: (id) => request("POST", `/api/chats/${id}/pr`),
  stopChat: (id) => request("POST", `/api/chats/${id}/stop`),
  approvePlan: (id, runId) => request("POST", `/api/chats/${id}/super/approve`, { run_id: runId }),
  continueSuper: (id) => request("POST", `/api/chats/${id}/super/continue`),
  appLink: (id) => request("POST", `/api/chats/${id}/app-link`),
  appStatus: (id) => request("GET", `/api/chats/${id}/app-status`),
  appStop: (id) => request("POST", `/api/chats/${id}/app-stop`),
  renameChat: (id, title) => request("PATCH", `/api/chats/${id}`, { title }),
  deleteChat: (id) => request("DELETE", `/api/chats/${id}`),
  chatEvents: (id, after) => request("GET", `/api/chats/${id}/events?after=${after || 0}`),
  chatChanges: (id, run) => request("GET", `/api/chats/${id}/changes${run ? `?run=${run}` : ""}`),
  chatDiff: async (id, path, run) => (await request("GET", `/api/chats/${id}/diff?path=${q(path)}${run ? `&run=${run}` : ""}`, undefined, { raw: true })).text(),
  chatArchive: async (id) => (await request("GET", `/api/chats/${id}/archive`, undefined, { raw: true })).blob(),

  providers: () => request("GET", "/api/keys/providers"),
  listKeys: () => request("GET", "/api/keys"),
  addKey: (data) => request("POST", "/api/keys", data),
  updateKey: (id, data) => request("PATCH", `/api/keys/${id}`, data),
  deleteKey: (id) => request("DELETE", `/api/keys/${id}`),
  checkKey: (id) => request("POST", `/api/keys/${id}/check`),
  allModels: () => request("GET", "/api/keys/models/all"),
  searchServices: () => request("GET", "/api/search/services"),
  listSearchKeys: () => request("GET", "/api/search/keys"),
  addSearchKey: (data) => request("POST", "/api/search/keys", data),
  updateSearchKey: (id, data) => request("PATCH", `/api/search/keys/${id}`, data),
  deleteSearchKey: (id) => request("DELETE", `/api/search/keys/${id}`),
  checkSearchKey: (id) => request("POST", `/api/search/keys/${id}/check`),
  testSearch: (query) => request("POST", "/api/search/test", { query }),
  kaggle: () => request("GET", "/api/kaggle"),
  addKaggle: (data) => request("POST", "/api/kaggle/accounts", data),
  updateKaggle: (name, data) => request("PATCH", `/api/kaggle/accounts/${q(name)}`, data),
  deleteKaggle: (name) => request("DELETE", `/api/kaggle/accounts/${q(name)}`),
  kaggleStart: () => request("POST", "/api/kaggle/start"),
  kaggleStop: () => request("POST", "/api/kaggle/stop"),
  getEngine: () => request("GET", "/api/engine"),
  setEngine: (engine) => request("PUT", "/api/engine", { engine }),
  listRoles: () => request("GET", "/api/agent-roles"),
  saveRole: (role, data) => request("PUT", `/api/agent-roles/${q(role)}`, data),
  resetRole: (role) => request("DELETE", `/api/agent-roles/${q(role)}`),
  autoRoles: (check = true) => request("POST", "/api/agent-roles/auto", { check }),
  autoRolesStatus: () => request("GET", "/api/agent-roles/auto"),
  listSkills: () => request("GET", "/api/skills"),
  getSkill: (name) => request("GET", `/api/skills/${q(name)}`),
  addSkillFile: (file) => { const f = new FormData(); f.append("file", file); return request("POST", "/api/skills", f); },
  importSkill: (url) => request("POST", "/api/skills/import", { url }),
  deleteSkill: (name) => request("DELETE", `/api/skills/${q(name)}`),
  downloads: () => request("GET", "/api/downloads", undefined, { authRequired: false }),

  /** The radar (news + API catalogue). With the last ETag: null when nothing changed (HTTP 304). */
  async radar(etag) {
    const res = await request("GET", "/api/radar", undefined, { raw: true, headers: etag ? { "If-None-Match": etag } : null });
    if (!res) return null;
    return { etag: res.headers.get("etag"), data: await res.json() };
  },
  radarBadge: (since) => request("GET", `/api/radar/badge?since=${q(since || "")}`),
  radarRefresh: () => request("POST", "/api/radar/refresh"),
};
