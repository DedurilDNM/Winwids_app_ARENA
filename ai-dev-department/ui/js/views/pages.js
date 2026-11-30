// Search, Artifacts and Plugins.

import { api } from "../api.js";
import { t } from "../i18n.js";
import { closeAll, openMenu } from "../menu.js";
import { $, $$, ago, confirmBox, dialog, errorText, esc, ic, markdown, toast } from "../ui.js";

const repoName = (r) => (r ? r.split("/")[1] : t("Без репозитория"));

// ------------------------------------------------------------------ search

function hl(text, q) {
  if (!q) return esc(text);
  const i = text.toLowerCase().indexOf(q.toLowerCase());
  if (i < 0) return esc(text);
  return `${esc(text.slice(0, i))}<mark>${esc(text.slice(i, i + q.length))}</mark>${esc(text.slice(i + q.length))}`;
}

export function renderSearch(view, ctx) {
  ctx.setTitle(t("Поиск"));
  view.innerHTML = `<div class="page"><div class="page-in page-in--narrow"><label class="field">${ic("search")}<input id="q" type="search" placeholder="${esc(t("Поиск по сессиям"))}" aria-label="${esc(t("Поиск по сессиям"))}" autocomplete="off" data-testid="search-input"><span class="kbd hide-narrow">${esc(t("Esc — очистить"))}</span></label><div class="search-results" id="sres" role="listbox" aria-label="${esc(t("Результаты"))}"></div></div></div>`;
  const q = $("#q", view);
  const res = $("#sres", view);
  let active = 0;
  const draw = () => {
    const v = q.value.trim();
    const hits = ctx.chats().filter((c) => !v || c.title.toLowerCase().includes(v.toLowerCase()) || (c.repo || "").toLowerCase().includes(v.toLowerCase()));
    if (!hits.length) {
      res.innerHTML = `<div class="empty-note">${esc(v ? t("Ничего не найдено по запросу «{q}». Поиск идёт по названиям сессий и репозиториям.", { q: v }) : t("Сессий пока нет."))}</div>`;
      return;
    }
    const groups = new Map();
    hits.forEach((c) => { const g = repoName(c.repo); if (!groups.has(g)) groups.set(g, []); groups.get(g).push(c); });
    let n = 0;
    res.innerHTML = (v ? "" : `<div class="sr-group">${esc(t("Недавние"))}</div>`) + [...groups.entries()].map(([g, list]) => (v ? `<div class="sr-group">${esc(g)}</div>` : "")
      + list.map((c) => `<button type="button" class="sr-row${n === active ? " is-active" : ""}" role="option" aria-selected="${n === active}" data-n="${n++}" data-go="#/chat/${c.id}">${ic("code-xml", "icon--sm")}<span class="t">${hl(c.title, v)}</span><span class="when">${v ? "" : `${esc(g)} · `}${esc(ago(c.updated_at))}</span></button>`).join("")).join("");
  };
  q.addEventListener("input", () => { active = 0; draw(); });
  q.addEventListener("keydown", (e) => {
    const rows = $$(".sr-row", res);
    if (e.key === "ArrowDown") { e.preventDefault(); active = Math.min(active + 1, rows.length - 1); draw(); $$(".sr-row", res)[active]?.scrollIntoView({ block: "nearest" }); }
    if (e.key === "ArrowUp") { e.preventDefault(); active = Math.max(active - 1, 0); draw(); $$(".sr-row", res)[active]?.scrollIntoView({ block: "nearest" }); }
    if (e.key === "Enter") { e.preventDefault(); rows[active]?.click(); }
    if (e.key === "Escape" && q.value) { e.stopPropagation(); q.value = ""; draw(); }
  });
  draw();
  const stop = ctx.onChats(draw);
  setTimeout(() => { if (!matchMedia("(hover: none)").matches) q.focus(); }, 0);
  return stop;
}

// ------------------------------------------------------------------ artifacts

const ART = { html: ["Прототипы", "Прототип", "file-code"], image: ["Изображения", "Изображение", "image"], doc: ["Документы", "Документ", "file-text"], sheet: ["Таблицы", "Таблица", "table"] };
const artType = (k) => (k === "html" ? "html" : k === "image" ? "image" : k === "sheet" ? "sheet" : "doc");

export async function renderArtifacts(view, ctx) {
  ctx.setTitle(t("Артефакты"));
  view.innerHTML = `<div class="page"><div class="page-in"><div class="page-head"><h1>${esc(t("Артефакты"))}</h1><span class="count"></span></div><div class="filters" role="group" aria-label="${esc(t("Тип"))}"></div><div class="art-grid" data-testid="artifacts"><div class="empty-note">${esc(t("Загружаю…"))}</div></div></div></div>`;
  let list = [];
  let filter = "all";
  const grid = $(".art-grid", view);
  try { list = await api.listArtifacts(); } catch (e) { grid.innerHTML = `<div class="empty-note">${esc(errorText(e))}</div>`; return () => {}; }
  const links = new Map();
  const fit = () => $$(".art-prev", view).forEach((p) => { const fr = $("iframe", p); if (fr) fr.style.transform = `scale(${p.clientWidth / 1280})`; });
  const ro = new ResizeObserver(fit);
  ro.observe(grid);
  const paint = () => {
    $(".count", view).textContent = String(list.length);
    $(".filters", view).innerHTML = [["all", t("Все"), list.length], ...Object.entries(ART).map(([k, v]) => [k, t(v[0]), list.filter((a) => artType(a.kind) === k).length])]
      .map(([k, l, n]) => `<button type="button" class="filter" data-filter="${k}" aria-pressed="${filter === k}">${esc(l)}<span class="muted">${n}</span></button>`).join("");
    const shown = list.filter((a) => filter === "all" || artType(a.kind) === filter);
    if (!shown.length) {
      grid.innerHTML = `<div class="empty-note">${esc(list.length ? t("Нет файлов этого типа.") : t("Здесь появятся прототипы, изображения, документы и таблицы, которые агенты покажут в сессиях."))}</div>`;
      return;
    }
    grid.innerHTML = shown.map((a, i) => {
      const type = ART[artType(a.kind)];
      const name = a.path.split("/").pop();
      return `<button type="button" class="art" data-go="#/chat/${a.chat_id}" data-i="${i}" aria-label="${esc(`${t(type[1])} ${name} — ${a.chat_title}`)}"><div class="art-prev" data-prev="${esc(a.kind)}"><div class="art-ph">${ic(type[2])}</div></div><div class="art-info"><span class="nm">${esc(name)}</span><span class="mt">${ic(type[2])}<span>${esc(t(type[1]))} · ${esc(a.chat_title)} · ${esc(ago(a.at))}</span></span></div></button>`;
    }).join("");
    // live previews for the first cards (a signed link each)
    shown.slice(0, 24).forEach(async (a, i) => {
      if (a.kind !== "html" && a.kind !== "image") return;
      const key = `${a.chat_id}|${a.path}`;
      try {
        if (!links.has(key)) links.set(key, await api.chatLink(a.chat_id, a.path));
        const prev = $(`.art[data-i="${i}"] .art-prev`, grid);
        if (!prev) return;
        const url = esc(links.get(key));
        prev.innerHTML = a.kind === "html" ? `<iframe src="${url}" title="" tabindex="-1" aria-hidden="true" loading="lazy" sandbox="allow-scripts" referrerpolicy="no-referrer"></iframe>` : `<img src="${url}" alt="" loading="lazy">`;
        fit();
      } catch { /* the placeholder stays */ }
    });
  };
  $(".filters", view).addEventListener("click", (e) => { const b = e.target.closest("[data-filter]"); if (b) { filter = b.dataset.filter; paint(); $(`[data-filter="${filter}"]`, view)?.focus(); } });
  paint();
  return () => ro.disconnect();
}

// ------------------------------------------------------------------ plugins

export async function renderPlugins(view, ctx, tab = "skills") {
  ctx.setTitle(t("Плагины"));
  let skills = [];
  let gh = null;
  view.innerHTML = `<div class="page"><div class="page-in"><div class="page-head"><h1>${esc(t("Плагины"))}</h1><div class="acts" data-acts></div></div><div class="tabs" role="tablist"></div><div data-body><div class="empty-note">${esc(t("Загружаю…"))}</div></div><input type="file" accept=".zip,.md" hidden data-file></div></div>`;
  const body = $("[data-body]", view);
  const file = $("[data-file]", view);
  const load = async () => {
    [skills, gh] = await Promise.all([api.listSkills(), api.githubStatus().catch(() => null)]);
    paint();
  };
  function paint() {
    $(".tabs", view).innerHTML = `<button type="button" class="tab" role="tab" data-tab="skills" aria-selected="${tab === "skills"}">${esc(t("Скиллы"))} <span class="n">${skills.length}</span></button><button type="button" class="tab" role="tab" data-tab="mcp" aria-selected="${tab === "mcp"}">${esc(t("Интеграции"))} <span class="n">2</span></button>`;
    $("[data-acts]", view).innerHTML = tab === "skills" ? `<button type="button" class="btn" data-plug="upload">${ic("upload")}<span class="hide-narrow">${esc(t("Загрузить"))}</span></button><button type="button" class="btn" data-plug="github" aria-haspopup="dialog" aria-expanded="false" data-testid="skill-github">${ic("link")}<span>${esc(t("По ссылке GitHub"))}</span></button><button type="button" class="btn" data-plug="official" data-testid="skill-official">${ic("package")}<span class="hide-narrow">${esc(t("Официальные скиллы Anthropic"))}</span><span class="only-narrow">Anthropic</span></button>` : "";
    if (tab === "skills") {
      body.innerHTML = skills.length ? `<div class="plug-grid">${skills.map((s) => `<section class="plug" data-testid="skill" aria-label="${esc(s.name)}"><div class="plug-top"><span class="nm mono">${esc(s.name)}</span>${s.source === "user" ? `<button type="button" class="ib muted plug-x" data-del="${esc(s.name)}" aria-label="${esc(t("Удалить скилл"))}" data-tip="${esc(t("Удалить скилл"))}">${ic("trash-2")}</button>` : ""}</div><div class="ds">${esc(s.description || "")}</div><div class="src">${ic(s.source === "user" ? "upload" : "badge-check")}<span>${esc(s.source === "user" ? t("Ваш") : t("Встроенный"))}</span><button type="button" class="btn btn--sm btn--ghost" data-open="${esc(s.name)}">${esc(t("Открыть"))}</button></div></section>`).join("")}</div>`
        : `<div class="empty-note">${esc(t("Скиллов пока нет."))}</div>`;
      body.insertAdjacentHTML("afterbegin", `<p class="lead muted">${esc(t("Как в Claude Code: агент видит имя и описание скилла и сам открывает инструкции, когда задача подходит."))}</p>`);
    } else {
      const ok = gh?.connected;
      body.innerHTML = `<p class="lead muted">${esc(t("Инструменты, которые агенты получают без настройки."))}</p><div class="plug-grid">
        <section class="plug"><div class="plug-top"><span class="nm">AIDD · ${esc(t("файлы и скриншоты"))}</span><span class="pill pill--ok">${ic("circle-check")}${esc(t("встроено"))}</span></div><div class="ds">${esc(t("SendFile показывает файл в сессии (прототип, картинку, документ), Screenshot снимает страницу в браузере сервера и отдаёт снимок модели."))}</div><div class="src">${ic("server")}<span>${esc(t("Сервер AIDD"))}</span></div></section>
        <section class="plug"><div class="plug-top"><span class="nm">GitHub</span>${ok ? `<span class="pill pill--ok">${ic("circle-check")}${esc(gh.login || t("подключён"))}</span>` : `<span class="pill pill--warn">${ic("key-round")}${esc(t("не подключён"))}</span>`}</div><div class="ds">${esc(t("Сессии в репозитории: клон в рабочую ветку, коммиты после каждого хода, пул-реквест по кнопке."))}</div><div class="src">${ic("git-pull-request")}<span>${esc(t("Токен на сервере, зашифрован"))}</span><button type="button" class="btn btn--sm btn--ghost" data-go="#/settings/github">${esc(ok ? t("Настроить") : t("Подключить"))}</button></div></section></div>`;
    }
  }
  view.addEventListener("click", async (e) => {
    const tb = e.target.closest("[data-tab]");
    if (tb) { tab = tb.dataset.tab; paint(); $(`[data-tab="${tab}"]`, view)?.focus(); return; }
    const del = e.target.closest("[data-del]");
    if (del) {
      if (!(await confirmBox(t("Удалить скилл?"), del.dataset.del, t("Удалить")))) return;
      try { await api.deleteSkill(del.dataset.del); await load(); } catch (err) { toast(errorText(err), { error: true }); }
      return;
    }
    const op = e.target.closest("[data-open]");
    if (op) {
      try {
        const full = await api.getSkill(op.dataset.open);
        dialog(full.name, (b) => { b.innerHTML = `<p class="muted">${esc(full.description || "")}</p><div class="msg-text skill-body">${markdown(full.body || "")}</div>`; }, { width: 720 });
      } catch (err) { toast(errorText(err), { error: true }); }
      return;
    }
    const b = e.target.closest("[data-plug]");
    if (!b) return;
    if (b.dataset.plug === "upload") file.click();
    if (b.dataset.plug === "github") {
      openMenu(b, `<form class="pop-form"><label class="lbl" for="gh-url">${esc(t("Ссылка на репозиторий, папку скилла или SKILL.md"))}</label><input id="gh-url" class="input input--full" placeholder="https://github.com/owner/repo" required data-testid="skill-url"><p class="muted small">${esc(t("Найду все скиллы (папки со SKILL.md) и скачаю их целиком. Проверьте лицензию в репозитории."))}</p><div class="pop-acts"><span class="pop-err err-text"></span><button type="submit" class="btn btn--sm btn--primary">${esc(t("Добавить"))}</button></div></form>`, {
        role: "dialog", label: t("Скилл по ссылке GitHub"), placement: "bottom", align: "end", width: 380, focusEl: (el) => $("#gh-url", el).focus(),
        onOpen: (el) => $("form", el).addEventListener("submit", async (ev) => {
          ev.preventDefault();
          const err = $(".pop-err", el);
          err.textContent = t("Скачиваю…");
          try {
            const res = await api.importSkill($("#gh-url", el).value.trim());
            const names = (res.installed || []).map((x) => x.name);
            toast(names.length > 1 ? t("Добавлено скиллов: {n}", { n: names.length }) : t("Скилл {name} добавлен", { name: names[0] || "" }));
            closeAll(false);
            await load();
          } catch (x) { err.textContent = errorText(x); }
        }),
      });
    }
    if (b.dataset.plug === "official") {
      b.disabled = true;
      const was = b.innerHTML;
      b.innerHTML = `${ic("loader-circle", "spin")}${esc(t("Скачиваю…"))}`;
      try {
        const res = await api.importSkill("https://github.com/anthropics/skills");
        toast(t("Официальные скиллы Anthropic: {n}", { n: (res.installed || []).length }));
        await load();
      } catch (err) { toast(errorText(err), { error: true }); b.disabled = false; b.innerHTML = was; }
    }
  });
  file.addEventListener("change", async () => {
    if (!file.files[0]) return;
    try { const s = await api.addSkillFile(file.files[0]); toast(t("Скилл {name} добавлен", { name: s.name })); await load(); } catch (err) { toast(errorText(err), { error: true }); }
    file.value = "";
  });
  try { await load(); } catch (err) { body.innerHTML = `<div class="empty-note">${esc(errorText(err))}</div>`; }
  return () => {};
}
