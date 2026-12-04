// Радар: AI news as it happens and the catalogue of services that give API keys (limits,
// trials, whether a card is needed), with filters, a link to the key pool, and «new» marked.
//
// The server reads the sources about once an hour (app/radar). This screen asks it every
// 5 minutes while visible, with the last ETag, so a quiet hour costs one tiny 304. What
// appeared after the previous visit is highlighted; leaving the screen marks it read.
// Filters live in the address (#/radar/apis?f=nocard,free&sort=rpd), so a view can be shared.

import { api } from "../api.js";
import { t, tn } from "../i18n.js";
import { closeAll, mi, openMenu } from "../menu.js";
import { $, $$, ago, dialog, errorText, esc, ic, pref, toast } from "../ui.js";
import { addKey } from "./settings.js";

const POLL_MS = 5 * 60 * 1000;
const FAST_MS = 5000;
const SEEN = "radar.seen";
const ts = (s) => Date.parse(s || "") || 0;

// ------------------------------------------------------------------ «new»: what the user has not seen

export const radarSeen = () => pref.get(SEEN) || new Date(Date.now() - 864e5).toISOString();
function latestStamp(data) {
  let m = 0;
  let out = null;
  for (const x of [...(data?.news || []).map((n) => n.first_seen), ...(data?.services || []).map((s) => s.changed_at)]) {
    if (ts(x) > m) { m = ts(x); out = x; }
  }
  return out;
}
export function markRadarSeen(data) {
  const s = latestStamp(data);
  if (s && ts(s) > ts(radarSeen())) pref.set(SEEN, s);
  window.dispatchEvent(new CustomEvent("aidd:radar-seen"));
}

// ------------------------------------------------------------------ formatting

const kfmt = (n) => (n >= 1e9 ? `${+(n / 1e9).toFixed(1)}B` : n >= 1e6 ? `${+(n / 1e6).toFixed(1)}M` : n >= 1e4 ? `${Math.round(n / 1e3)}K` : n >= 1e3 ? `${+(n / 1e3).toFixed(1)}K` : String(n));
const val = (v) => (v == null ? null : Array.isArray(v) ? `${kfmt(v[0])}–${kfmt(v[1])}` : kfmt(v));
const top = (v) => (v == null ? -1 : Array.isArray(v) ? v[1] : v);
const dash = `<span class="muted" title="${esc(t("нет данных"))}">—</span>`;
const ext = (href, label, cls = "") => (href ? `<a class="${cls}" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(label)}${ic("external-link", "icon--xs")}</a>` : "");

const KIND = { aggregator: "агрегатор", inference: "хостинг моделей", lab: "разработчик моделей", cloud: "облако", router: "на своём сервере" };
const CONF = { official: ["официальная страница", "ok"], sources: ["по обзорам", "neutral"], conflict: ["источники расходятся", "warn"], estimate: ["оценка, проверить", "neutral"] };
const CARD = { no: "Не нужна", yes: "Нужна", paid: "Для оплаты" };

function accessPill(s) {
  if (s.access === "free") return `<span class="pill pill--ok">${esc(t("Бесплатно"))}</span>`;
  if (s.access === "trial") {
    const tr = s.trial || {};
    const amount = tr.usd ? `$${tr.usd}` : tr.tokens ? t("{n} токенов", { n: kfmt(tr.tokens) }) : "";
    return `<span class="pill pill--neutral">${ic("gift")}${esc(amount ? t("Пробный {a}", { a: amount }) : t("Пробный"))}</span>`;
  }
  return `<span class="pill pill--neutral">${esc(t("Платно"))}</span>`;
}

function tokensCell(l) {
  const parts = [];
  if (l.tpm != null) parts.push(t("{n}/мин", { n: val(l.tpm) }));
  if (l.tpd != null) parts.push(t("{n}/день", { n: val(l.tpd) }));
  if (l.tokens_month != null) parts.push(t("{n}/мес", { n: val(l.tokens_month) }));
  return parts.length ? parts.map((p) => `<span>${esc(p)}</span>`).join("") : dash;
}

const dayKey = (d) => `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
function dayLabel(d) {
  const today = new Date();
  const y = new Date(Date.now() - 864e5);
  if (dayKey(d) === dayKey(today)) return t("Сегодня");
  if (dayKey(d) === dayKey(y)) return t("Вчера");
  return d.toLocaleDateString(t("ru-RU"), { day: "numeric", month: "long", ...(d.getFullYear() !== today.getFullYear() ? { year: "numeric" } : {}) });
}
const hhmm = (d) => d.toLocaleTimeString(t("ru-RU"), { hour: "2-digit", minute: "2-digit" });

// ------------------------------------------------------------------ the address keeps the view

function readState(arg) {
  const [tab, qs] = String(arg || "news").split("?");
  const p = new URLSearchParams(qs || "");
  return {
    tab: tab === "apis" ? "apis" : "news",
    q: p.get("q") || "",
    tag: p.get("tag") || "all",
    src: p.get("src") || "",
    f: new Set((p.get("f") || "").split(",").filter(Boolean)),
    sort: p.get("sort") || "rpd",
    open: p.get("open") || "",
  };
}
function writeState(S) {
  const p = new URLSearchParams();
  if (S.q) p.set("q", S.q);
  if (S.tab === "news") {
    if (S.tag !== "all") p.set("tag", S.tag);
    if (S.src) p.set("src", S.src);
  } else {
    if (S.f.size) p.set("f", [...S.f].join(","));
    if (S.sort !== "rpd") p.set("sort", S.sort);
    if (S.open) p.set("open", S.open);
  }
  const qs = p.toString().replace(/%2C/g, ",");
  history.replaceState(history.state, "", `#/radar/${S.tab}${qs ? `?${qs}` : ""}`);
}

// ------------------------------------------------------------------ filters

const NEWS_TAGS = [["all", "Все"], ["new", "Новое"], ["models", "Модели"], ["pricing", "Цены"], ["limits", "Лимиты"], ["free", "Бесплатное"], ["api", "API"]];
const newsTag = (n, tag, seen) => (tag === "all" ? true : tag === "new" ? ts(n.first_seen) > seen : (n.tags || []).includes(tag) || (tag === "models" && n.kind === "model") || (tag === "limits" && n.kind === "limits"));

const SVC_FILTERS = [
  ["nocard", "Без карты", (s) => s.card === "no"],
  ["free", "Бесплатно", (s) => s.access === "free"],
  ["trial", "Пробный период", (s) => s.access === "trial" || Boolean(s.trial)],
  ["openai", "OpenAI-совместимые", (s) => s.openai],
  ["pool", "Работают в котле", (s) => Boolean(s.pool)],
  ["mine", "Есть мой ключ", (s, ctx) => ctx.mine(s)],
  ["changed", "Изменилось", (s, ctx) => ts(s.changed_at) > ctx.seen],
];
const SORTS = [["rpd", "Запросов в день"], ["rpm", "Запросов в минуту"], ["tokens", "Токенов в день"], ["trial", "Пробный кредит"], ["name", "Название"]];
const sortKey = {
  rpd: (s) => top(s.limits.rpd),
  rpm: (s) => top(s.limits.rpm),
  tokens: (s) => Math.max(top(s.limits.tpd), s.limits.tokens_month != null ? top(s.limits.tokens_month) / 30 : -1),
  trial: (s) => (s.trial?.usd ?? -1),
};

// ------------------------------------------------------------------ the screen

export async function renderRadar(view, ctx, arg) {
  const S = readState(arg);
  ctx.setTitle(t("Радар"));
  let data = null;
  let etag = null;
  let error = null;
  let keys = [];
  let timer = 0;
  let alive = true;
  const seen = ts(radarSeen()); // fixed for this visit: what is new stays marked until you leave

  view.innerHTML = `<div class="page"><div class="page-in page-in--wide rd">
    <div class="page-head"><h1>${esc(t("Радар"))}</h1><span class="rd-status muted small" data-status aria-live="polite"></span>
      <div class="acts"><button type="button" class="btn" data-r="sources" aria-haspopup="dialog">${ic("rss")}<span class="hide-narrow">${esc(t("Источники"))}</span><span class="n" data-src-n></span></button>
      <button type="button" class="btn" data-r="refresh" data-testid="radar-refresh">${ic("refresh-cw")}<span>${esc(t("Обновить"))}</span></button></div></div>
    <p class="lead muted">${esc(t("Новости ИИ и сервисы, которые дают API-ключи: лимиты, пробные периоды, нужна ли карта. Проверяется каждый час; новое с прошлого визита подсвечено."))}</p>
    <div class="tabs" role="tablist" aria-label="${esc(t("Радар"))}"></div>
    <div class="rd-tools"><div class="filters" role="group" aria-label="${esc(t("Фильтры"))}" data-filters></div>
      <div class="rd-right"><label class="field field--sm">${ic("search", "icon--sm")}<input type="search" data-q autocomplete="off" data-testid="radar-search"></label><span data-sort></span></div></div>
    <div data-body aria-busy="true"></div></div></div>`;
  const body = $("[data-body]", view);
  const qIn = $("[data-q]", view);
  qIn.value = S.q;

  const mineSet = () => {
    const prov = new Set();
    const hosts = new Set();
    for (const k of keys) {
      prov.add(k.provider);
      if (k.base_url) { try { hosts.add(new URL(k.base_url).host); } catch { /* not a URL */ } }
    }
    return (s) => {
      if (!s.pool) return false;
      if (s.pool.provider !== "custom") return prov.has(s.pool.provider);
      try { return hosts.has(new URL(s.pool.base_url).host); } catch { return false; }
    };
  };
  let mine = mineSet();

  // ---------------------------------------------------------------- painting

  function paintHead() {
    const n = data?.news || [];
    const newN = n.filter((x) => ts(x.first_seen) > seen).length;
    const chg = (data?.services || []).filter((s) => ts(s.changed_at) > seen).length;
    $(".tabs", view).innerHTML = `<button type="button" class="tab" role="tab" data-tab="news" aria-selected="${S.tab === "news"}" data-testid="radar-tab-news">${ic("newspaper")}${esc(t("Новости"))}${newN ? `<span class="rd-new-n">${esc(tn(newN, "новая", "новых", "новых"))}</span>` : `<span class="n">${n.length}</span>`}</button>`
      + `<button type="button" class="tab" role="tab" data-tab="apis" aria-selected="${S.tab === "apis"}" data-testid="radar-tab-apis">${ic("key-round")}${esc(t("Сервисы API"))}${chg ? `<span class="rd-new-n">${esc(tn(chg, "изменение", "изменения", "изменений"))}</span>` : `<span class="n">${(data?.services || []).length}</span>`}</button>`;
    const st = $("[data-status]", view);
    if (!data) st.textContent = "";
    else if (data.refreshing) st.innerHTML = `${ic("loader-circle", "icon--sm spin")} ${esc(t("Проверяю источники…"))}`;
    else st.textContent = data.refreshed_at ? t("Обновлено {a}", { a: ago(data.refreshed_at) }) + (data.next_at ? t(", следующее в {h}", { h: hhmm(new Date(data.next_at)) }) : "") : t("Ещё не обновлялось");
    if (data) {
      const ok = data.sources.filter((s) => s.ok).length;
      const bad = data.sources.filter((s) => s.error).length;
      const sn = $("[data-src-n]", view);
      sn.textContent = `${ok}/${data.sources.length}`;
      sn.className = `n${bad ? " err-text" : ""}`;
    }
    qIn.placeholder = S.tab === "news" ? t("Поиск по новостям") : t("Сервис, модель…");
    qIn.setAttribute("aria-label", qIn.placeholder);
  }

  function paintFilters() {
    const box = $("[data-filters]", view);
    const sortBox = $("[data-sort]", view);
    if (S.tab === "news") {
      const n = data?.news || [];
      box.innerHTML = NEWS_TAGS.map(([k, l]) => {
        const c = n.filter((x) => newsTag(x, k, seen)).length;
        if (k === "new" && !c) return "";
        return `<button type="button" class="filter${k === "new" ? " filter--new" : ""}" data-tag="${k}" aria-pressed="${S.tag === k}">${esc(t(l))}<span class="muted">${c}</span></button>`;
      }).join("") + `<button type="button" class="filter" data-r="src" aria-haspopup="menu" aria-expanded="false">${ic("rss")}${esc(S.src ? (data?.sources.find((s) => s.id === S.src)?.name || S.src) : t("Все источники"))}${ic("chevron-down", "icon--xs")}</button>`;
      sortBox.innerHTML = "";
    } else {
      const svcs = data?.services || [];
      const c = { mine, seen };
      box.innerHTML = SVC_FILTERS.map(([k, l, fn]) => {
        const n = svcs.filter((s) => fn(s, c)).length;
        if ((k === "changed" || k === "mine") && !n) return "";
        return `<button type="button" class="filter${k === "changed" ? " filter--new" : ""}" data-f="${k}" aria-pressed="${S.f.has(k)}" data-testid="radar-f-${k}">${k === "nocard" ? ic("credit-card") : ""}${esc(t(l))}<span class="muted">${n}</span></button>`;
      }).join("") + (S.f.size ? `<button type="button" class="filter filter--clear" data-r="clear">${ic("x")}${esc(t("Сбросить"))}</button>` : "");
      sortBox.innerHTML = `<button type="button" class="selbtn selbtn--sm" data-r="sort" aria-haspopup="menu" aria-expanded="false" aria-label="${esc(t("Сортировка"))}">${ic("arrow-up-down")}<span>${esc(t(SORTS.find((x) => x[0] === S.sort)?.[1] || SORTS[0][1]))}</span></button>`;
    }
  }

  function skeleton() {
    body.innerHTML = `<div class="rd-skel" aria-hidden="true">${"<div></div>".repeat(5)}</div>`;
  }

  function paintBody() {
    body.setAttribute("aria-busy", data ? "false" : "true");
    if (error && !data) {
      body.innerHTML = `<div class="rd-empty"><p>${esc(t("Не удалось загрузить радар: {e}", { e: error }))}</p><button type="button" class="btn" data-r="retry">${ic("rotate-cw")}${esc(t("Повторить"))}</button></div>`;
      return;
    }
    if (!data) { skeleton(); return; }
    if (S.tab === "news") paintNews(); else paintApis();
  }

  function paintNews() {
    const q = S.q.trim().toLowerCase();
    const all = data.news;
    const list = all.filter((n) => newsTag(n, S.tag, seen) && (!S.src || n.source === S.src)
      && (!q || `${n.title} ${n.summary} ${n.source_name}`.toLowerCase().includes(q)));
    if (!all.length) {
      body.innerHTML = `<div class="rd-empty"><p>${esc(t("Новостей пока нет. Радар читает источники раз в час; первое чтение — через минуту после запуска сервера."))}</p><button type="button" class="btn" data-r="refresh">${ic("refresh-cw")}${esc(t("Проверить сейчас"))}</button></div>`;
      return;
    }
    if (!list.length) {
      body.innerHTML = `<div class="rd-empty"><p>${esc(t("Ничего не подходит под фильтры."))}</p><button type="button" class="btn" data-r="reset-news">${esc(t("Сбросить фильтры"))}</button></div>`;
      return;
    }
    const svcName = new Map(data.services.map((s) => [s.id, s.name.replace(/\s*\(.*\)$/, "")]));
    let last = "";
    let html = "";
    const newCount = list.filter((n) => ts(n.first_seen) > seen).length;
    if (newCount) html += `<div class="rd-unread">${ic("radar")}<span>${esc(tn(newCount, "новость с прошлого визита", "новости с прошлого визита", "новостей с прошлого визита"))}</span><button type="button" class="btn btn--sm btn--ghost" data-r="read">${esc(t("Отметить прочитанным"))}</button></div>`;
    for (const n of list) {
      const d = new Date(n.published || n.first_seen);
      const k = dayKey(d);
      if (k !== last) { html += `<h2 class="rd-day">${esc(dayLabel(d))}</h2>`; last = k; }
      const isNew = ts(n.first_seen) > seen;
      const kindPill = n.kind === "limits" ? `<span class="pill pill--warn">${ic("circle-gauge")}${esc(t("лимиты"))}</span>` : n.kind === "model" ? `<span class="pill pill--neutral">${ic("cpu")}${esc(t("модель"))}</span>` : "";
      const chips = (n.services || []).filter((id) => svcName.has(id)).map((id) => `<button type="button" class="rd-chip" data-open-svc="${esc(id)}" data-tip="${esc(t("Открыть в каталоге"))}">${esc(svcName.get(id))}</button>`).join("");
      html += `<article class="nw${isNew ? " is-new" : ""}" data-testid="radar-news"><time class="nw-time" datetime="${esc(n.published || n.first_seen)}">${esc(hhmm(d))}</time><div class="nw-body">
        <a class="nw-title" href="${esc(n.url)}" target="_blank" rel="noopener noreferrer">${esc(n.title)}</a>
        ${n.summary ? `<p class="nw-sum">${esc(n.summary)}</p>` : ""}
        <div class="nw-meta"><span class="nw-src">${esc(n.source_name)}</span>${isNew ? `<span class="pill pill--new">${esc(t("новое"))}</span>` : ""}${kindPill}${chips}</div></div></article>`;
    }
    body.innerHTML = html;
  }

  function serviceRows() {
    const q = S.q.trim().toLowerCase();
    const c = { mine, seen };
    const active = SVC_FILTERS.filter(([k]) => S.f.has(k));
    let list = data.services.filter((s) => active.every(([, , fn]) => fn(s, c))
      && (!q || [s.name, ...(s.aliases || []), ...(s.models || []), s.note || "", KIND[s.kind] || ""].join(" ").toLowerCase().includes(q)));
    const key = sortKey[S.sort];
    list = list.slice().sort((a, b) => (key ? key(b) - key(a) : 0) || a.name.localeCompare(b.name));
    return list;
  }

  function paintApis() {
    const list = serviceRows();
    if (!list.length) {
      body.innerHTML = `<div class="rd-empty"><p>${esc(t("Ни один сервис не подходит под фильтры."))}</p><button type="button" class="btn" data-r="clear">${esc(t("Сбросить фильтры"))}</button></div>`;
      return;
    }
    const head = `<div class="svc-head" aria-hidden="true"><div class="svc-grid"><span>${esc(t("Сервис"))}</span><span>${esc(t("Доступ"))}</span><span>${esc(t("Карта"))}</span><span class="num">${esc(t("В минуту"))}</span><span class="num">${esc(t("В день"))}</span><span class="num">${esc(t("Токены"))}</span></div><span class="svc-acts-h">${esc(t("Ключ"))}</span></div>`;
    body.innerHTML = `<p class="rd-note muted small">${esc(t("Лимиты бесплатных тарифов меняются часто. У каждой строки — источник и дата проверки; страницы лимитов Groq, Gemini и OpenRouter Радар сверяет сам каждый час."))}</p><div class="svc-list" role="list" data-testid="radar-services">${head}${list.map(serviceRow).join("")}</div>`;
    if (S.open) {
      const el = $(`.svc[data-svc="${CSS.escape(S.open)}"]`, body);
      el?.scrollIntoView({ block: "nearest" });
    }
  }

  function serviceRow(s) {
    const l = s.limits || {};
    const open = S.open === s.id;
    const changed = ts(s.changed_at) > seen;
    const has = mine(s);
    const num = (v, label) => `<span class="svc-c num"><span class="lbl-m">${esc(t(label))}</span>${val(v) != null ? `<b>${esc(val(v))}</b>` : dash}</span>`;
    const pool = s.pool ? `<button type="button" class="btn btn--sm${has ? "" : " btn--accent"}" data-pool="${esc(s.id)}" data-testid="radar-pool">${ic(has ? "check" : "plus")}${esc(has ? t("В котле") : t("В котёл"))}</button>` : "";
    return `<div class="svc${open ? " is-open" : ""}${changed ? " is-new" : ""}" role="listitem" data-svc="${esc(s.id)}" data-testid="radar-service">
      <div class="svc-row"><button type="button" class="svc-main svc-grid" data-toggle="${esc(s.id)}" aria-expanded="${open}" aria-controls="svc-d-${esc(s.id)}">
        <span class="svc-name">${ic("chevron-right", "icon--xs svc-chev")}<span class="svc-t"><b title="${esc(s.name)}">${esc(s.name)}</b><span class="svc-kind"><span>${esc(t(KIND[s.kind] || s.kind))}</span>${s.live ? `<span class="svc-live" data-tip="${esc(t("Цифры сверены с сайтом {a}", { a: ago(s.live.at) }))}">${ic("radar", "icon--xs")}${esc(t("сверено"))}</span>` : ""}${changed ? `<span class="pill pill--new pill--xs">${esc(t("изменилось"))}</span>` : ""}</span></span></span>
        <span class="svc-c"><span class="lbl-m">${esc(t("Доступ"))}</span>${accessPill(s)}</span>
        <span class="svc-c"><span class="lbl-m">${esc(t("Карта"))}</span>${s.card ? `<span class="${s.card === "no" ? "ok-text" : ""}">${esc(t(CARD[s.card]))}</span>` : `<span class="muted">${esc(t("неизвестно"))}</span>`}</span>
        ${num(l.rpm, "В минуту")}${num(l.rpd, "В день")}
        <span class="svc-c num svc-tok"><span class="lbl-m">${esc(t("Токены"))}</span>${tokensCell(l)}</span>
      </button>
      <span class="svc-acts">${s.keys_url ? ext(s.keys_url, t("Ключ"), "btn btn--sm") : ""}${pool}</span></div>
      <div class="svc-detail" id="svc-d-${esc(s.id)}"${open ? "" : " hidden"}>${open ? detail(s) : ""}</div></div>`;
  }

  function detail(s) {
    const [cl, cc] = CONF[s.confidence] || [s.confidence, "neutral"];
    const live = s.live;
    let liveHtml = "";
    if (live?.rows?.length) {
      liveHtml = `<div class="svc-sec"><h4>${esc(t("Таблица лимитов с сайта"))} <span class="muted small">${esc(ago(live.at))}</span></h4><div class="svc-tbl-wrap"><table class="svc-tbl"><thead><tr><th>${esc(t("Модель"))}</th><th>RPM</th><th>RPD</th><th>TPM</th><th>TPD</th></tr></thead><tbody>${live.rows.map((r) => `<tr${r.model === live.model ? ' class="is-lead"' : ""}><td class="mono">${esc(r.model)}</td>${["rpm", "rpd", "tpm", "tpd"].map((k) => `<td>${r[k] != null ? esc(kfmt(r[k])) : "—"}</td>`).join("")}</tr>`).join("")}</tbody></table></div></div>`;
    } else if (live?.free_models != null) {
      liveHtml = `<div class="svc-sec"><h4>${esc(t("Сейчас на сайте"))} <span class="muted small">${esc(ago(live.at))}</span></h4><p>${esc(t("Моделей: {m}, из них бесплатных: {f}", { m: live.models, f: live.free_models }))}</p>${live.free_sample?.length ? `<div class="svc-models">${live.free_sample.map((m) => `<span class="mono">${esc(m)}</span>`).join("")}</div>` : ""}</div>`;
    }
    const poolLine = s.pool ? (s.pool.provider === "custom"
      ? `<p class="small muted">${esc(t("В котле — как «Свой (OpenAI-совместимый)», адрес:"))} <span class="mono">${esc(s.pool.base_url)}</span></p>`
      : `<p class="small muted">${esc(t("Котёл умеет этот сервис напрямую."))}</p>`) : `<p class="small muted">${esc(t("Котёл пока не умеет этот сервис."))}</p>`;
    return `${ts(s.changed_at) && s.change ? `<div class="svc-change${ts(s.changed_at) > seen ? " is-new" : ""}">${ic("circle-gauge")}<span><b>${esc(t("Изменилось {a}:", { a: ago(s.changed_at) }))}</b> ${esc(s.change)}</span></div>` : ""}
      <div class="svc-cols"><div class="svc-sec"><h4>${esc(t("Как получить ключ"))}</h4><ol class="svc-steps">${(s.steps || []).map((x) => `<li>${esc(x)}</li>`).join("")}</ol>${poolLine}
        <p class="svc-links">${ext(s.site, t("Сайт"))}${ext(s.docs_url, t("Документация"))}${ext(s.limits_url, t("Лимиты"))}</p></div>
      <div class="svc-sec"><h4>${esc(t("Лимиты и условия"))}</h4>${s.limits_scope ? `<p>${esc(s.limits_scope)}</p>` : ""}<p class="muted">${esc(s.note || "")}</p>
        ${s.phone ? `<p class="small">${ic("info", "icon--xs")} ${esc(t("Нужно подтверждение телефона"))}</p>` : ""}
        ${s.models?.length ? `<div class="svc-models">${s.models.map((m) => `<span class="mono">${esc(m)}</span>`).join("")}</div>` : ""}</div></div>
      ${liveHtml}
      <p class="svc-src small"><span class="pill pill--${cc}">${esc(t(cl))}</span><span class="muted">${esc(t("проверено {d}", { d: new Date(s.checked).toLocaleDateString(t("ru-RU"), { day: "numeric", month: "short", year: "numeric" }) }))}</span>${(s.sources || []).map((x) => ext(x.url, x.name)).join("")}</p>`;
  }

  function paint() {
    paintHead();
    paintFilters();
    paintBody();
  }

  // ---------------------------------------------------------------- data

  async function load({ quiet = false } = {}) {
    clearTimeout(timer);
    try {
      const res = await api.radar(etag);
      if (!alive) return;
      error = null;
      if (res) { data = res.data; etag = res.etag; paint(); } else if (!quiet) paintHead();
    } catch (err) {
      if (!alive) return;
      error = errorText(err);
      if (!data) paint(); else if (!quiet) toast(error, { error: true });
    }
    if (alive) timer = setTimeout(() => { if (!document.hidden) load({ quiet: true }); else schedule(); }, data?.refreshing ? FAST_MS : POLL_MS);
  }
  const schedule = () => { clearTimeout(timer); timer = setTimeout(() => load({ quiet: true }), data?.refreshing ? FAST_MS : POLL_MS); };
  const onVisible = () => { if (!document.hidden) load({ quiet: true }); };
  document.addEventListener("visibilitychange", onVisible);
  const loadKeys = async () => { try { keys = (await api.listKeys()).keys || []; mine = mineSet(); if (data && S.tab === "apis") paint(); } catch { /* the catalogue works without it */ } };

  // ---------------------------------------------------------------- actions

  function setTab(tab) {
    if (tab === S.tab) return;
    S.tab = tab;
    S.q = "";
    qIn.value = "";
    writeState(S);
    paint();
    $(`[data-tab="${tab}"]`, view)?.focus();
  }

  function openService(id) {
    S.tab = "apis";
    S.open = id;
    S.q = "";
    qIn.value = "";
    S.f.clear();
    writeState(S);
    paint();
    $(`.svc[data-svc="${CSS.escape(id)}"] .svc-main`, view)?.focus();
  }

  function toggle(id) {
    const row = $(`.svc[data-svc="${CSS.escape(id)}"]`, body);
    if (!row) return;
    const open = S.open !== id;
    if (S.open && S.open !== id) {
      const prev = $(`.svc[data-svc="${CSS.escape(S.open)}"]`, body);
      if (prev) { prev.classList.remove("is-open"); $(".svc-main", prev).setAttribute("aria-expanded", "false"); const d = $(".svc-detail", prev); d.hidden = true; d.innerHTML = ""; }
    }
    S.open = open ? id : "";
    const s = data.services.find((x) => x.id === id);
    row.classList.toggle("is-open", open);
    $(".svc-main", row).setAttribute("aria-expanded", String(open));
    const d = $(".svc-detail", row);
    d.innerHTML = open ? detail(s) : "";
    d.hidden = !open;
    writeState(S);
  }

  async function refreshNow(btn) {
    btn.disabled = true;
    try {
      const r = await api.radarRefresh();
      if (r.refreshing) { if (data) { data = { ...data, refreshing: true }; paintHead(); } }
      else toast(r.added ? t("Найдено нового: {n}", { n: r.added }) : t("Нового нет"));
      etag = null;
      await load({ quiet: true });
    } catch (err) { toast(err.status === 429 ? t("Только что обновлялось — попробуйте через пару минут") : errorText(err), { error: true }); }
    btn.disabled = false;
  }

  function sourcesDialog() {
    dialog(t("Источники Радара"), (b) => {
      const kinds = { feed: t("лента новостей"), openrouter_models: t("список моделей"), limits_page: t("страница лимитов") };
      b.innerHTML = `<p class="muted small">${esc(t("Каждый источник читается раз в час с условным запросом: если нового нет, сервер отвечает пустым «не изменилось». Сломанный источник перепроверяется реже (до раза в сутки) и не мешает остальным."))}</p><div class="rd-srcs">${(data?.sources || []).map((s) => `<div class="rd-src"><span class="pill pill--${s.error ? "err" : s.ok ? "ok" : "neutral"}">${ic(s.error ? "circle-x" : s.ok ? "circle-check" : "clock")}${esc(s.error ? t("ошибка") : s.ok ? t("работает") : t("ещё не читался"))}</span><div class="rd-src-t"><a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer">${esc(s.name)}</a><span class="muted small">${esc(kinds[s.kind] || s.kind)}${s.checked_at ? `, ${esc(t("проверен {a}", { a: ago(s.checked_at) }))}` : ""}${s.error ? ` — ${esc(s.error)}` : ""}</span></div></div>`).join("")}</div>`;
    }, { width: 560 });
  }

  // on the screen's own root: #view is reused by every screen, its listeners would pile up
  $(".rd", view).addEventListener("click", async (e) => {
    const tb = e.target.closest("[data-tab]");
    if (tb) { setTab(tb.dataset.tab); return; }
    const tg = e.target.closest("[data-tag]");
    if (tg) { S.tag = tg.dataset.tag; writeState(S); paintFilters(); paintBody(); $(`[data-tag="${S.tag}"]`, view)?.focus(); return; }
    const f = e.target.closest("[data-f]");
    if (f) { const k = f.dataset.f; if (S.f.has(k)) S.f.delete(k); else S.f.add(k); writeState(S); paintFilters(); paintBody(); $(`[data-f="${k}"]`, view)?.focus(); return; }
    const os = e.target.closest("[data-open-svc]");
    if (os) { openService(os.dataset.openSvc); return; }
    const tgl = e.target.closest("[data-toggle]");
    if (tgl) { toggle(tgl.dataset.toggle); return; }
    const pl = e.target.closest("[data-pool]");
    if (pl) {
      const s = data.services.find((x) => x.id === pl.dataset.pool);
      try {
        const providers = await api.providers();
        addKey(providers, () => loadKeys(), { provider: s.pool.provider, base_url: s.pool.base_url || "", label: s.name.replace(/\s*\(.*\)$/, ""), keys_url: s.keys_url });
      } catch (err) { toast(errorText(err), { error: true }); }
      return;
    }
    const r = e.target.closest("[data-r]");
    if (!r) return;
    const act = r.dataset.r;
    if (act === "refresh") refreshNow(r);
    if (act === "retry") { error = null; paint(); load(); }
    if (act === "sources") sourcesDialog();
    if (act === "clear") { S.f.clear(); S.q = ""; qIn.value = ""; writeState(S); paintFilters(); paintBody(); }
    if (act === "reset-news") { S.tag = "all"; S.src = ""; S.q = ""; qIn.value = ""; writeState(S); paintFilters(); paintBody(); }
    if (act === "read") { markRadarSeen(data); ctx.go(location.hash); }
    if (act === "src") {
      if (r.getAttribute("aria-expanded") === "true") { closeAll(true); return; }
      const feeds = (data?.sources || []).filter((s) => data.news.some((n) => n.source === s.id));
      openMenu(r, mi({ label: t("Все источники"), radio: true, checked: !S.src, cmd: "src", arg: "" })
        + feeds.map((s) => mi({ label: s.name, radio: true, checked: S.src === s.id, cmd: "src", arg: s.id })).join(""), {
        placement: "bottom", align: "start", width: 240, label: t("Источник"),
        onSelect: (c, a) => { S.src = a || ""; writeState(S); paintFilters(); paintBody(); },
      });
    }
    if (act === "sort") {
      if (r.getAttribute("aria-expanded") === "true") { closeAll(true); return; }
      openMenu(r, SORTS.map(([k, l]) => mi({ label: t(l), radio: true, checked: S.sort === k, cmd: "sort", arg: k })).join(""), {
        placement: "bottom", align: "end", width: 220, label: t("Сортировка"),
        onSelect: (c, a) => { S.sort = a; writeState(S); paintFilters(); paintBody(); },
      });
    }
  });
  let qTimer = 0;
  qIn.addEventListener("input", () => { clearTimeout(qTimer); qTimer = setTimeout(() => { S.q = qIn.value; writeState(S); paintBody(); }, 120); });
  qIn.addEventListener("keydown", (e) => { if (e.key === "Escape" && qIn.value) { e.stopPropagation(); qIn.value = ""; S.q = ""; writeState(S); paintBody(); } });

  paint();
  loadKeys();
  await load();
  return () => {
    alive = false;
    clearTimeout(timer);
    clearTimeout(qTimer);
    document.removeEventListener("visibilitychange", onVisible);
    if (data) markRadarSeen(data); // leaving: what you saw is no longer new
  };
}
