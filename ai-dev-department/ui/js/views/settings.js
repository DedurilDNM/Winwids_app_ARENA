// Settings: API keys (the pool), web search keys, Kaggle GPU accounts, models and roles, engine, GitHub, profile, language, the desktop app.

import { api, auth } from "../api.js";
import { lang, roleName, setLang, t } from "../i18n.js";
import { closeAll, mi, openMenu, sep } from "../menu.js";
import { effortSubmenu, modelsSubmenu } from "../composer.js";
import { $, $$, confirmBox, dialog, errorText, esc, ic, mmss, sizeText, sleep, toast } from "../ui.js";

export const SECTIONS = [["keys", "Ключи API", "key-round"], ["search", "Веб-поиск", "search"], ["kaggle", "Kaggle GPU", "server"], ["roles", "Модели и роли", "users"], ["engine", "Движок", "cpu"],
  ["github", "GitHub", "git-pull-request"], ["profile", "Профиль", "user"], ["lang", "Язык", "languages"], ["app", "Приложения", "monitor-smartphone"]];
const ROLE_NOTE = { Orchestrator: "ведущий: разбирает задачу и раздаёт работу", Architect: "структура, решения, ADR", Coder: "пишет и правит код",
  Reviewer: "проверяет изменения", Tester: "тесты, проверки, скриншоты", Integrator: "собирает итог, коммиты, PR" };
const KEY_STATUS = { available: ["доступен", "ok", "circle-check"], limited: ["лимит", "warn", "clock"], invalid: ["не принят", "err", "circle-x"], disabled: ["выключен", "neutral", "circle"] };
const pill = (s) => { const [l, c, i] = KEY_STATUS[s] || [s, "neutral", "circle"]; return `<span class="pill pill--${c}">${ic(i)}${esc(t(l))}</span>`; };
const kTok = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n || 0));

let installPrompt = null;
addEventListener("beforeinstallprompt", (e) => { e.preventDefault(); installPrompt = e; });

export async function renderSettings(view, ctx, sec = "keys") {
  if (!SECTIONS.some((s) => s[0] === sec)) sec = "keys";
  ctx.setTitle(t("Настройки"));
  view.innerHTML = `<div class="settings"><nav class="set-nav" aria-label="${esc(t("Разделы настроек"))}"><h2>${esc(t("Настройки"))}</h2>${SECTIONS.map((s) => `<button type="button" class="nav-item" data-go="#/settings/${s[0]}" ${s[0] === sec ? 'aria-current="page"' : ""}>${ic(s[2])}${esc(t(s[1]))}</button>`).join("")}</nav><div class="set-body"><div class="set-in" data-testid="settings-${sec}"></div></div></div>`;
  const box = $(".set-in", view);
  $('.set-nav [aria-current="page"]', view)?.scrollIntoView({ block: "nearest", inline: "center" });
  const timers = [];
  try {
    if (sec === "keys") await keys(box, timers);
    if (sec === "search") await webSearch(box, timers);
    if (sec === "kaggle") await kaggle(box, timers);
    if (sec === "roles") await roles(box);
    if (sec === "engine") await engine(box);
    if (sec === "github") await github(box);
    if (sec === "profile") profile(box, ctx);
    if (sec === "lang") language(box, ctx);
    if (sec === "app") await apps(box);
  } catch (err) {
    box.innerHTML = `<div class="empty-note">${esc(errorText(err))}</div>`;
  }
  return () => timers.forEach(clearInterval);
}

// ------------------------------------------------------------------ keys

async function keys(box, timers) {
  const providers = await api.providers();
  box.innerHTML = `<h1>${esc(t("Ключи API"))}</h1><p class="lead">${esc(t("Котёл ключей: каждый запрос берёт самый свободный ключ. Ключ упёрся в лимит — запрос уходит на другой, а этот перепроверяется сам и возвращается."))}</p><div class="keys-sum"><span class="num" data-sum></span><span class="sp"></span><button type="button" class="btn btn--primary" data-add aria-haspopup="dialog" data-testid="key-add">${ic("plus")}${esc(t("Добавить ключ"))}</button></div><div class="rows" data-testid="keys"></div>`;
  const list = $(".rows", box);
  let data = { keys: [], summary: {} };
  let fetchedAt = 0;
  const paint = () => {
    const s = data.summary;
    $("[data-sum]", box).textContent = t("{n} в котле: {a} доступно · {l} на лимите · {i} с ошибкой", { n: data.keys.length, a: s.available || 0, l: s.limited || 0, i: s.invalid || 0 });
    const passed = (Date.now() - fetchedAt) / 1000;
    list.innerHTML = data.keys.length ? data.keys.map((k) => `<div class="key-row" data-testid="key"><div class="who"><div class="t">${esc(k.provider_name)} · ${esc(k.label)}</div><div class="d"><span class="mono">••••${esc(k.tail)}</span> · ${esc(k.reason || t("запросов: {n} · токенов: {t}", { n: k.requests, t: kTok(k.tokens_in + k.tokens_out) }))}</div></div><div class="state">${pill(k.status)}<span class="when">${k.next_check_in != null ? `${esc(t("перепроверка через"))} <b>${mmss(Math.max(0, k.next_check_in - passed))}</b>` : k.busy ? esc(t("в работе: {n}", { n: k.busy })) : esc(t("без ограничений"))}</span></div><span class="ctl"><button type="button" class="btn btn--sm" data-check="${k.id}">${esc(t("Проверить"))}</button><button type="button" class="ib muted" data-menu="${k.id}" aria-label="${esc(t("Действия с ключом"))}" aria-haspopup="menu" aria-expanded="false">${ic("ellipsis")}</button></span></div>`).join("")
      : `<div class="srow"><div class="txt"><div class="t">${esc(t("Котёл пуст"))}</div><div class="d">${esc(t("Добавьте ключ OpenRouter, Anthropic или другого агрегатора — без него агенты не работают."))}</div></div></div>`;
  };
  const load = async () => { data = await api.listKeys(); fetchedAt = Date.now(); paint(); };
  const first = load(); // the buttons work while the list loads
  timers.push(setInterval(() => load().catch(() => {}), 8000));
  timers.push(setInterval(() => $$(".key-row .when b", box).length && paint(), 1000));

  box.addEventListener("click", async (e) => {
    const chk = e.target.closest("[data-check]");
    if (chk) {
      chk.disabled = true;
      chk.innerHTML = `${ic("loader-circle", "spin")}${esc(t("Проверяю"))}`;
      try { const r = await api.checkKey(Number(chk.dataset.check)); toast(r.outcome === "ok" ? t("Ключ доступен") : t("Проверка: {r}", { r: r.key?.reason || r.outcome })); } catch (err) { toast(errorText(err), { error: true }); }
      await load();
      return;
    }
    const m = e.target.closest("[data-menu]");
    if (m) {
      const k = data.keys.find((x) => x.id === Number(m.dataset.menu));
      openMenu(m, mi({ icon: k.status === "disabled" ? "play" : "square", label: k.status === "disabled" ? t("Включить") : t("Выключить"), cmd: "toggle" }) + sep
        + mi({ icon: "trash-2", html: `<span class="err-text">${esc(t("Удалить из котла"))}</span>`, label: "delete", cmd: "del" }), {
        placement: "bottom", align: "end", width: 220, label: t("Действия с ключом"),
        onSelect: async (cmd) => {
          closeAll(false);
          try {
            if (cmd === "toggle") await api.updateKey(k.id, { disabled: k.status !== "disabled" });
            if (cmd === "del") {
              if (!(await confirmBox(t("Удалить ключ?"), `${k.label} ••••${k.tail}`, t("Удалить")))) return;
              await api.deleteKey(k.id);
            }
            await load();
          } catch (err) { toast(errorText(err), { error: true }); }
        },
      });
      return;
    }
    if (e.target.closest("[data-add]")) addKey(providers, load);
  });
  await first;
}

/** The «add a key» dialog. preset (from the radar's catalogue): {provider, base_url, label, keys_url}. */
export function addKey(providers, done, preset = {}) {
  dialog(t("Ключ в котёл"), (body, close) => {
    let prov = providers.some((p) => p.id === preset.provider) ? preset.provider : providers[0]?.id;
    body.innerHTML = `<form class="dlg-form"><label class="lbl">${esc(t("Агрегатор"))}<button type="button" class="selbtn selbtn--full" data-prov aria-haspopup="menu" aria-expanded="false" data-testid="key-provider"><span></span>${ic("chevrons-up-down")}</button></label>
      <label class="lbl">${esc(t("Ключ"))}<input class="input input--full mono" type="password" autocomplete="off" required data-key data-testid="key-secret"></label>
      <label class="lbl">${esc(t("Название (необязательно)"))}<input class="input input--full" data-label maxlength="80"></label>
      <label class="lbl" data-base-wrap hidden>${esc(t("Адрес OpenAI-совместимого сервиса"))}<input class="input input--full mono" data-base placeholder="https://…/v1"></label>
      <p class="muted small">${esc(t("Ключ хранится зашифрованным; виден только по последним 4 символам."))}</p>
      <div class="dlg-acts"><span class="pop-err err-text"></span><button type="button" class="btn" data-no>${esc(t("Отмена"))}</button><button type="submit" class="btn btn--primary" data-testid="key-submit">${esc(t("Проверить и добавить"))}</button></div></form>`;
    if (preset.label) $("[data-label]", body).value = preset.label;
    if (preset.base_url) $("[data-base]", body).value = preset.base_url;
    if (preset.keys_url) $(".dlg-form > .muted.small", body).insertAdjacentHTML("beforebegin", `<p class="small"><a href="${esc(preset.keys_url)}" target="_blank" rel="noopener noreferrer">${esc(t("Где взять ключ"))} ${ic("external-link", "icon--xs")}</a></p>`);
    const sync = () => {
      const p = providers.find((x) => x.id === prov);
      $("[data-prov] span", body).textContent = p?.name || "";
      $("[data-base-wrap]", body).hidden = !p?.needs_base_url;
      $("[data-key]", body).placeholder = p?.key_hint || "";
    };
    sync();
    $("[data-prov]", body).addEventListener("click", (e) => {
      openMenu(e.currentTarget, providers.map((p) => mi({ label: p.name, radio: true, checked: p.id === prov, cmd: "p", arg: p.id })).join(""), {
        placement: "bottom", align: "start", width: 280, label: t("Агрегатор"),
        onSelect: (cmd, arg) => { prov = arg; sync(); },
      });
    });
    $("[data-no]", body).onclick = () => close();
    $("form", body).addEventListener("submit", async (e) => {
      e.preventDefault();
      const err = $(".pop-err", body);
      err.textContent = t("Проверяю ключ…");
      const submit = $("[type=submit]", body);
      submit.disabled = true;
      try {
        const base = $("[data-base-wrap]", body).hidden ? null : $("[data-base]", body).value.trim() || null;
        const k = await api.addKey({ provider: prov, key: $("[data-key]", body).value.trim(), label: $("[data-label]", body).value.trim(), base_url: base });
        toast(k.status === "available" ? t("Ключ проверен и добавлен") : t("Ключ добавлен, сейчас: {s}", { s: t(KEY_STATUS[k.status]?.[0] || k.status) }));
        close(true);
        done();
      } catch (x) { err.textContent = errorText(x); submit.disabled = false; }
    });
  }, { width: 460 });
}

// ------------------------------------------------------------------ web search for the agents

async function webSearch(box, timers) {
  const services = await api.searchServices();
  box.innerHTML = `<h1>${esc(t("Веб-поиск"))}</h1><p class="lead">${esc(t("Агенты ищут в интернете инструментом WebSearch через эти сервисы — по порядку списка. Ключ упёрся в лимит или не принят — поиск сразу уходит на следующий, а ключ сам вернётся после паузы. Когда не ответил ни один (или ключей нет) — DuckDuckGo."))}</p>
    <div class="keys-sum"><span class="num" data-sum></span><span class="sp"></span><button type="button" class="btn btn--primary" data-add aria-haspopup="dialog" data-testid="search-add">${ic("plus")}${esc(t("Добавить ключ"))}</button></div>
    <div class="rows" data-testid="search-keys"></div>
    <div class="set-sec"><h3>${esc(t("Проверить поиск"))}</h3><form class="search-test" data-test><input class="input" data-q maxlength="400" required placeholder="${esc(t("Например: новости ИИ за неделю"))}" data-testid="search-query"><button type="submit" class="btn" data-testid="search-run">${ic("search")}${esc(t("Найти"))}</button></form><div class="search-out" data-out aria-live="polite"></div></div>
    <div class="set-sec"><h3>${esc(t("Сервисы с бесплатным тарифом"))}</h3><div class="rows" data-testid="search-services">${services.map((s, i) => `<div class="srow"><span class="app-ic num">${i + 1}</span><div class="txt"><div class="t">${esc(s.name)}</div><div class="d">${esc(t(s.free))}</div></div><div class="ctl"><a class="btn btn--sm" href="${esc(s.keys_url)}" target="_blank" rel="noopener noreferrer">${esc(t(s.needs_key ? "Получить ключ" : "Как поставить"))} ${ic("external-link", "icon--xs")}</a><button type="button" class="btn btn--sm" data-add-svc="${esc(s.id)}">${ic("plus")}${esc(t("Добавить"))}</button></div></div>`).join("")}<div class="srow"><span class="app-ic">${ic("globe")}</span><div class="txt"><div class="t">DuckDuckGo</div><div class="d">${esc(t("без ключа: запасной вариант, на занятом сервере может попросить капчу"))}</div></div></div></div></div>`;
  const list = $("[data-testid=search-keys]", box);
  let data = { keys: [], summary: {} };
  let fetchedAt = 0;
  const paint = () => {
    const s = data.summary;
    $("[data-sum]", box).textContent = data.keys.length ? t("{n} ключей: {a} доступно · {l} на лимите · {i} с ошибкой", { n: data.keys.length, a: s.available || 0, l: s.limited || 0, i: s.invalid || 0 }) : t("Ключей нет: агенты ищут через DuckDuckGo");
    const passed = (Date.now() - fetchedAt) / 1000;
    list.innerHTML = data.keys.length ? data.keys.map((k) => `<div class="key-row" data-testid="search-key"><div class="who"><div class="t">${esc(k.service_name)} · ${esc(k.label)}</div><div class="d">${k.tail ? `<span class="mono">••••${esc(k.tail)}</span>` : `<span class="mono">${esc(k.base_url || "")}</span>`} · ${esc(k.reason || t("запросов: {n}", { n: k.requests }))}</div></div><div class="state">${pill(k.status)}<span class="when">${k.retry_in != null ? `${esc(t("снова через"))} <b>${mmss(Math.max(0, k.retry_in - passed))}</b>` : ""}</span></div><span class="ctl"><button type="button" class="btn btn--sm" data-check="${k.id}">${esc(t("Проверить"))}</button><button type="button" class="ib muted" data-menu="${k.id}" aria-label="${esc(t("Действия с ключом"))}" aria-haspopup="menu" aria-expanded="false">${ic("ellipsis")}</button></span></div>`).join("")
      : `<div class="srow"><div class="txt"><div class="t">${esc(t("Ключей поиска нет"))}</div><div class="d">${esc(t("Добавьте Tavily или другой сервис ниже — бесплатных тарифов хватает на тысячи поисков в месяц."))}</div></div></div>`;
  };
  const load = async () => { data = await api.listSearchKeys(); fetchedAt = Date.now(); paint(); };
  const first = load();
  timers.push(setInterval(() => load().catch(() => {}), 15000));
  timers.push(setInterval(() => $$(".key-row .when b", box).length && paint(), 1000));

  $("[data-test]", box).addEventListener("submit", async (e) => {
    e.preventDefault();
    const out = $("[data-out]", box);
    const btn = $("[data-test] [type=submit]", box);
    btn.disabled = true;
    out.innerHTML = `<div class="muted small">${ic("loader-circle", "spin")} ${esc(t("Ищу…"))}</div>`;
    try {
      const r = await api.testSearch($("[data-q]", box).value.trim());
      const skipped = r.tried.filter((x) => x.kind !== "empty").map((x) => `${x.name}${x.label ? ` (${x.label})` : ""}: ${x.error}`);
      const head = r.ok ? t("Ответил {s}: результатов {n}", { s: r.service_name, n: r.results.length }) : t("Поиск не удался");
      out.innerHTML = `<p class="small ${r.ok ? "" : "err-text"}" data-testid="search-answer"><b>${esc(head)}</b>${skipped.length ? ` · ${esc(t("пропущены"))}: ${esc(skipped.join("; "))}` : ""}</p>${r.results.length ? `<div class="rows">${r.results.map((x) => `<div class="srow srow--col"><a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer" class="t">${esc(x.title || x.url)}</a><div class="d muted small mono">${esc(x.url)}</div>${x.snippet || x.date ? `<div class="d small">${esc([x.date, x.snippet].filter(Boolean).join(" · "))}</div>` : ""}</div>`).join("")}</div>` : ""}`;
    } catch (err) { out.innerHTML = `<p class="small err-text">${esc(errorText(err))}</p>`; } finally { btn.disabled = false; }
    load().catch(() => {});
  });

  box.addEventListener("click", async (e) => {
    const chk = e.target.closest("[data-check]");
    if (chk) {
      chk.disabled = true;
      chk.innerHTML = `${ic("loader-circle", "spin")}${esc(t("Проверяю"))}`;
      try { const r = await api.checkSearchKey(Number(chk.dataset.check)); toast(r.ok ? t("Ключ работает") : t("Проверка: {r}", { r: r.reason || r.outcome }), { error: !r.ok }); } catch (err) { toast(errorText(err), { error: true }); }
      await load();
      return;
    }
    const m = e.target.closest("[data-menu]");
    if (m) {
      const k = data.keys.find((x) => x.id === Number(m.dataset.menu));
      openMenu(m, mi({ icon: k.status === "disabled" ? "play" : "square", label: k.status === "disabled" ? t("Включить") : t("Выключить"), cmd: "toggle" }) + sep
        + mi({ icon: "trash-2", html: `<span class="err-text">${esc(t("Удалить ключ"))}</span>`, label: "delete", cmd: "del" }), {
        placement: "bottom", align: "end", width: 220, label: t("Действия с ключом"),
        onSelect: async (cmd) => {
          closeAll(false);
          try {
            if (cmd === "toggle") await api.updateSearchKey(k.id, { disabled: k.status !== "disabled" });
            if (cmd === "del") {
              if (!(await confirmBox(t("Удалить ключ?"), `${k.service_name} · ${k.label}${k.tail ? ` ••••${k.tail}` : ""}`, t("Удалить")))) return;
              await api.deleteSearchKey(k.id);
            }
            await load();
          } catch (err) { toast(errorText(err), { error: true }); }
        },
      });
      return;
    }
    const svc = e.target.closest("[data-add-svc]");
    if (svc) return addSearchKey(services, load, svc.dataset.addSvc);
    if (e.target.closest("[data-add]")) addSearchKey(services, load);
  });
  await first;
}

/** The «add a search key» dialog; `service`: the one to start with. */
function addSearchKey(services, done, service = "") {
  dialog(t("Ключ веб-поиска"), (body, close) => {
    let svc = services.some((s) => s.id === service) ? service : services[0]?.id;
    body.innerHTML = `<form class="dlg-form"><label class="lbl">${esc(t("Сервис"))}<button type="button" class="selbtn selbtn--full" data-svc aria-haspopup="menu" aria-expanded="false" data-testid="search-service"><span></span>${ic("chevrons-up-down")}</button></label>
      <p class="small" data-free></p>
      <label class="lbl" data-key-wrap>${esc(t("Ключ"))}<input class="input input--full mono" type="password" autocomplete="off" data-key data-testid="search-secret"></label>
      <label class="lbl" data-base-wrap hidden>${esc(t("Адрес SearXNG"))}<input class="input input--full mono" data-base placeholder="https://searx.example.com"></label>
      <label class="lbl">${esc(t("Название (необязательно)"))}<input class="input input--full" data-label maxlength="80"></label>
      <p class="muted small">${esc(t("Ключ проверяется одним поиском и хранится зашифрованным; виден только по последним 4 символам."))}</p>
      <div class="dlg-acts"><span class="pop-err err-text"></span><button type="button" class="btn" data-no>${esc(t("Отмена"))}</button><button type="submit" class="btn btn--primary" data-testid="search-submit">${esc(t("Проверить и добавить"))}</button></div></form>`;
    const sync = () => {
      const s = services.find((x) => x.id === svc);
      $("[data-svc] span", body).textContent = s?.name || "";
      $("[data-free]", body).innerHTML = s ? `${esc(t(s.free))} · <a href="${esc(s.keys_url)}" target="_blank" rel="noopener noreferrer">${esc(t(s.needs_key ? "Где взять ключ" : "Как поставить"))} ${ic("external-link", "icon--xs")}</a>` : "";
      $("[data-key-wrap]", body).hidden = !s?.needs_key;
      $("[data-key]", body).required = Boolean(s?.needs_key);
      $("[data-key]", body).placeholder = s?.key_hint || "";
      $("[data-base-wrap]", body).hidden = !s?.needs_base_url;
      $("[data-base]", body).required = Boolean(s?.needs_base_url);
    };
    sync();
    $("[data-svc]", body).addEventListener("click", (e) => {
      openMenu(e.currentTarget, services.map((s) => mi({ label: s.name, radio: true, checked: s.id === svc, cmd: "s", arg: s.id })).join(""), {
        placement: "bottom", align: "start", width: 280, label: t("Сервис"),
        onSelect: (cmd, arg) => { svc = arg; sync(); },
      });
    });
    $("[data-no]", body).onclick = () => close();
    $("form", body).addEventListener("submit", async (e) => {
      e.preventDefault();
      const err = $(".pop-err", body);
      const submit = $("[type=submit]", body);
      err.textContent = t("Проверяю ключ…");
      submit.disabled = true;
      try {
        const s = services.find((x) => x.id === svc);
        const k = await api.addSearchKey({ service: svc, key: s.needs_key ? $("[data-key]", body).value.trim() : "", label: $("[data-label]", body).value.trim(), base_url: s.needs_base_url ? $("[data-base]", body).value.trim() : null });
        toast(k.status === "available" ? t("Ключ проверен и добавлен") : t("Ключ добавлен, сейчас: {s}", { s: t(KEY_STATUS[k.status]?.[0] || k.status) }));
        close(true);
        done().catch(() => {});
      } catch (x) { err.textContent = errorText(x); submit.disabled = false; }
    });
  }, { width: 460 });
}

// ------------------------------------------------------------------ Kaggle GPU accounts (the local Qwen gateway)

const KAGGLE_URL = "https://www.kaggle.com/settings";
const ACC_STATE = {
  running: ["работает", "ok", "circle-check"], starting: ["запускается", "neutral", "loader-circle"],
  draining: ["передаёт работу", "neutral", "refresh-cw"], ready: ["свободен", "ok", "circle"],
  limited: ["квота кончилась", "warn", "clock"], busy: ["2 сессии заняты", "warn", "clock"],
  invalid: ["токен не принят", "err", "circle-x"], error: ["не запустился", "err", "circle-x"], disabled: ["выключен", "neutral", "circle"],
};
const accPill = (s) => { const [l, c, i] = ACC_STATE[s] || [s, "neutral", "circle"]; return `<span class="pill pill--${c}">${ic(i, s === "starting" ? "spin" : "")}${esc(t(l))}</span>`; };
const hrs = (h) => (h == null ? "?" : h >= 10 ? h.toFixed(0) : h.toFixed(1));
const dayTime = (ts) => new Date(ts * 1000).toLocaleString(t("ru-RU"), { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const NOT_CONNECTED = {
  no_custom_key: "Шлюз Qwen не найден. Добавьте его в «Ключи API» как «Свой (OpenAI-совместимый)» с адресом шлюза …/v1 — раздел найдёт его сам.",
  no_gateway: "Ни один «свой» ключ не ведёт на шлюз Qwen с аккаунтами Kaggle. Если шлюз уже в котле, его нужно обновить (ops/deploy.py).",
  unreachable: "Шлюз Qwen сейчас не отвечает. Страница обновится сама.",
};

function gpuLine(d) {
  const names = (st) => d.accounts.filter((a) => a.state === st).map((a) => a.name).join(", ");
  if (d.serving) return t("GPU работает на {a}", { a: d.serving });
  if (names("starting")) return t("GPU запускается: {a}", { a: names("starting") });
  if (d.stopped_until) return t("GPU остановлен вручную, автозапуск с {t}", { t: new Date(d.stopped_until * 1000).toLocaleTimeString(t("ru-RU"), { hour: "2-digit", minute: "2-digit" }) });
  if (d.gpu_wanted) return t("GPU нужен, но свободных аккаунтов нет: отвечает CPU-кластер");
  return t("GPU выключен: запустится при следующем запросе");
}

/** The right-hand note of an account row (HTML): how long it runs, or when it can run again. */
function accWhen(a) {
  const now = Date.now() / 1000;
  if (a.state === "running" && a.running_since) return `${esc(t("в работе"))} <b>${mmss(now - a.running_since)}</b>`;
  if (a.state === "limited" && a.until) return esc(t("квота обновится {d}", { d: dayTime(a.until) }));
  if (a.until && a.until > now && ["busy", "error"].includes(a.state)) return `${esc(t("снова через"))} <b>${mmss(a.until - now)}</b>`;
  return "";
}

/** The detail line: the token's tail, the quota left, and the reason when the account cannot run. */
function accDetail(a) {
  const quota = a.quota ? t("квота {l} из {tot} ч", { l: hrs(a.quota.left_h), tot: hrs(a.quota.total_h) })
    : a.quota_error === "unsupported" ? t("квота неизвестна") : "";
  const why = ["invalid", "error", "draining"].includes(a.state) || !a.quota ? a.msg : "";
  return [a.token_tail ? `<span class="mono">••••${esc(a.token_tail)}</span>` : "", esc(quota), esc(why || "")].filter(Boolean).join(" · ")
    || esc(t("готов к запуску"));
}

async function kaggle(box, timers) {
  box.innerHTML = `<h1>Kaggle GPU</h1><p class="lead">${esc(t("Аккаунты Kaggle, на которых шлюз Qwen запускает GPU. Аккаунт без квоты, с двумя занятыми сессиями или с отклонённым токеном пропускается: шлюз сам запускает следующий свободный, а начатый ответ продолжается на другом бэкенде без остановки хода."))}</p><div data-body><div class="empty-note">${ic("loader-circle", "spin")} ${esc(t("Спрашиваю шлюз…"))}</div></div>`;
  const body = $("[data-body]", box);
  let data = null;
  const paint = () => {
    if (!data.connected) {
      body.innerHTML = `<div class="rows"><div class="srow"><span class="app-ic">${ic("server")}</span><div class="txt"><div class="t">${esc(t("Шлюз не подключён"))}</div><div class="d">${esc(t(NOT_CONNECTED[data.reason] || data.reason))}</div></div>${data.reason === "no_custom_key" ? `<div class="ctl"><button type="button" class="btn" data-go="#/settings/keys">${esc(t("Ключи API"))}</button></div>` : ""}</div></div>`;
      return;
    }
    const accs = data.accounts || [];
    const free = accs.filter((a) => ["ready", "running", "starting"].includes(a.state)).length;
    const gpuOn = Boolean(data.serving) || accs.some((a) => a.state === "starting");
    const peerErr = (data.peers || []).filter((p) => p.ok === false);
    body.innerHTML = `<div class="keys-sum"><span class="num" data-testid="kaggle-gpu">${esc(gpuLine(data))} · ${esc(t("свободно {f} из {n}", { f: free, n: accs.length }))}</span><span class="sp"></span>
      <button type="button" class="btn" data-gpu="${gpuOn ? "stop" : "start"}">${ic(gpuOn ? "square" : "play")}${esc(gpuOn ? t("Остановить GPU") : t("Запустить GPU"))}</button>
      <button type="button" class="btn btn--primary" data-add aria-haspopup="dialog" data-testid="kaggle-add">${ic("plus")}${esc(t("Добавить аккаунт"))}</button></div>
      <div class="rows" data-testid="kaggle-accounts">${accs.length ? accs.map((a) => `<div class="key-row" data-testid="kaggle-account"><div class="who"><div class="t">${esc(a.name)}${a.source === "deploy" ? ` <span class="pill pill--neutral">${esc(t("из деплоя"))}</span>` : ""}</div><div class="d" title="${esc(a.msg || "")}">${accDetail(a)}</div></div>
        <div class="state">${accPill(a.state)}<span class="when">${accWhen(a)}</span></div>
        <span class="ctl"><button type="button" class="btn btn--sm" data-recheck="${esc(a.name)}">${esc(t("Проверить"))}</button><button type="button" class="ib muted" data-amenu="${esc(a.name)}" aria-label="${esc(t("Действия с аккаунтом"))}" aria-haspopup="menu" aria-expanded="false">${ic("ellipsis")}</button></span></div>`).join("")
        : `<div class="srow"><div class="txt"><div class="t">${esc(t("Аккаунтов нет"))}</div><div class="d">${esc(t("Добавьте аккаунт Kaggle: без него GPU не запускается, отвечает CPU-кластер."))}</div></div></div>`}</div>
      <p class="muted small mt">${esc(t("Шлюз: {h}", { h: data.key?.host || "" }))}${data.min_quota_h ? ` · ${esc(t("аккаунт с квотой меньше {h} ч не запускается", { h: data.min_quota_h }))}` : ""}${peerErr.length ? ` · <span class="warn-text">${esc(t("копия на {u} не обновилась ({e}); повторю сам", { u: peerErr[0].url.split("//").pop(), e: peerErr[0].error || "?" }))}</span>` : ""}</p>`;
  };
  const load = async () => { data = await api.kaggle(); paint(); };
  const first = load();
  timers.push(setInterval(() => load().catch(() => {}), 10000));
  timers.push(setInterval(() => data?.connected && $$(".key-row .when b", box).length && paint(), 1000));

  box.addEventListener("click", async (e) => {
    const rc = e.target.closest("[data-recheck]");
    if (rc) {
      rc.disabled = true;
      rc.innerHTML = `${ic("loader-circle", "spin")}${esc(t("Проверяю"))}`;
      try { const r = await api.updateKaggle(rc.dataset.recheck, { recheck: true }); toast(t("{a}: {s}", { a: r.account.name, s: t(ACC_STATE[r.account.state]?.[0] || r.account.state) })); } catch (err) { toast(gwError(err), { error: true }); }
      await load().catch(() => {});
      return;
    }
    const m = e.target.closest("[data-amenu]");
    if (m) {
      const a = data.accounts.find((x) => x.name === m.dataset.amenu);
      openMenu(m, mi({ icon: a.enabled ? "square" : "play", label: a.enabled ? t("Выключить") : t("Включить"), cmd: "toggle" })
        + mi({ icon: "key-round", label: t("Заменить токен"), cmd: "replace" }) + sep
        + mi({ icon: "trash-2", html: `<span class="err-text">${esc(t("Удалить аккаунт"))}</span>`, label: "delete", cmd: "del" }), {
        placement: "bottom", align: "end", width: 220, label: t("Действия с аккаунтом"),
        onSelect: async (cmd) => {
          closeAll(false);
          try {
            if (cmd === "toggle") await api.updateKaggle(a.name, { enabled: !a.enabled });
            if (cmd === "replace") return addKaggle(load, a.name);
            if (cmd === "del") {
              if (!(await confirmBox(t("Удалить аккаунт?"), t("{a}: токен удалится со всех шлюзов, его прогон остановится.", { a: a.name }), t("Удалить")))) return;
              await api.deleteKaggle(a.name);
            }
            await load();
          } catch (err) { toast(errorText(err), { error: true }); }
        },
      });
      return;
    }
    const g = e.target.closest("[data-gpu]");
    if (g) {
      if (g.dataset.gpu === "stop" && !(await confirmBox(t("Остановить GPU?"), t("Прогон на Kaggle завершится в течение минуты, автозапуск выключится на 60 минут. Ответы продолжит CPU-кластер."), t("Остановить")))) return;
      g.disabled = true;
      try { await (g.dataset.gpu === "stop" ? api.kaggleStop() : api.kaggleStart()); toast(g.dataset.gpu === "stop" ? t("GPU останавливается") : t("Запуск GPU: шлюз выберет свободный аккаунт")); } catch (err) { toast(errorText(err), { error: true }); }
      await load().catch(() => {});
      return;
    }
    if (e.target.closest("[data-add]")) addKaggle(load);
  });
  await first;
}

const GW_ERRORS = [[/did not accept this token/, "Kaggle не принял этот токен (неверный, истёк или отозван)."],
  [/belongs to Kaggle user (\S+)/, "Токен принадлежит другому пользователю Kaggle: {1}."],
  [/could not check the token/, "Не удалось проверить токен в Kaggle сейчас. Попробуйте через минуту."],
  [/does not look like a Kaggle API token|kaggle\.json must hold/, "Это не похоже на токен Kaggle API или kaggle.json."],
  [/already added/, "Этот аккаунт уже добавлен: замените его токен в меню аккаунта."]];
/** The gateway's (English) error in the interface language. */
function gwError(err) {
  const msg = err?.detail || "";
  for (const [re, text] of GW_ERRORS) { const m = msg.match(re); if (m) return t(text, { 1: m[1] }); }
  return errorText(err);
}

/** The «add a Kaggle account» dialog; with `name`: a new token for that account. */
function addKaggle(done, name = "") {
  dialog(name ? t("Новый токен: {a}", { a: name }) : t("Аккаунт Kaggle"), (body, close) => {
    body.innerHTML = `<form class="dlg-form"><ol class="gh-steps"><li>${esc(t("Откройте"))} <a href="${KAGGLE_URL}" target="_blank" rel="noopener noreferrer">${esc(t("настройки Kaggle"))} ${ic("external-link", "icon--xs")}</a> → API → ${esc(t("создайте токен"))}.</li><li>${esc(t("Аккаунт должен быть подтверждён по телефону: иначе Kaggle не даёт GPU и интернет."))}</li><li>${esc(t("Вставьте токен (KGAT_…) или содержимое kaggle.json."))}</li></ol>
      <label class="lbl">${esc(t("Токен"))}<input class="input input--full mono" type="password" autocomplete="off" required minlength="16" data-token data-testid="kaggle-token" placeholder="KGAT_…"></label>
      <label class="lbl" ${name ? "hidden" : ""}>${esc(t("Имя пользователя Kaggle (необязательно, для сверки)"))}<input class="input input--full mono" data-user maxlength="50" autocomplete="off" value="${esc(name)}"></label>
      <p class="muted small">${esc(t("Токен уходит прямо на шлюз: он проверяет его в Kaggle и хранит на своих машинах. AIDD его не хранит, назад он не возвращается — виден только по последним 4 символам."))}</p>
      <div class="dlg-acts"><span class="pop-err err-text"></span><button type="button" class="btn" data-no>${esc(t("Отмена"))}</button><button type="submit" class="btn btn--primary" data-testid="kaggle-submit">${esc(t("Проверить и добавить"))}</button></div></form>`;
    $("[data-no]", body).onclick = () => close();
    $("form", body).addEventListener("submit", async (e) => {
      e.preventDefault();
      const err = $(".pop-err", body);
      const submit = $("[type=submit]", body);
      err.textContent = t("Шлюз проверяет токен в Kaggle…");
      submit.disabled = true;
      try {
        const r = await api.addKaggle({ token: $("[data-token]", body).value.trim(), user: $("[data-user]", body).value.trim(), replace: Boolean(name) });
        const st = r.account?.state;
        toast(st === "ready" || st === "running" || st === "starting" ? t("Аккаунт {a} добавлен", { a: r.account.name }) : t("Аккаунт {a} добавлен, сейчас: {s}", { a: r.account?.name, s: t(ACC_STATE[st]?.[0] || st) }));
        close(true);
        done().catch(() => {});
      } catch (x) {
        err.textContent = gwError(x);
        submit.disabled = false;
      }
    });
  }, { width: 500 });
}

// ------------------------------------------------------------------ roles

async function roles(box) {
  box.innerHTML = `<h1>${esc(t("Модели и роли"))}</h1><p class="lead">${esc(t("Какая модель и с каким мышлением работает в каждой роли режима «Отдел». Модель, выбранная в сессии, заменяет ведущего только для неё. Автоподбор не трогает роли, выбранные вами."))}</p><div class="keys-sum"><span class="muted" data-auto-note></span><span class="sp"></span><button type="button" class="btn" data-auto data-testid="auto-roles">${ic("refresh-cw")}${esc(t("Подобрать автоматически"))}</button></div><div class="rows" data-roles></div><div class="set-sec" data-rank hidden></div>`;
  const list = $("[data-roles]", box);
  let data = [];
  let skills = [];
  const paint = () => {
    list.innerHTML = data.map((r) => `<div class="role-row" data-testid="role"><div class="role-t"><div class="t">${esc(roleName(r.role))} ${r.auto ? `<span class="pill pill--neutral">${esc(t("авто"))}</span>` : ""} ${r.ready ? "" : `<span class="pill pill--warn">${esc(t("не настроена"))}</span>`}</div><div class="d">${esc(t(ROLE_NOTE[r.role] || ""))}${r.fallbacks?.length ? ` · ${esc(t("запасные"))}: ${esc(r.fallbacks.map((f) => f.model).join(", "))}` : ""}</div></div>
      <button type="button" class="selbtn" data-rmodel="${esc(r.role)}" aria-haspopup="menu" aria-expanded="false" data-testid="role-model"><span class="t">${esc(r.model || t("выбрать модель"))}</span>${ic("chevrons-up-down")}</button>
      <button type="button" class="selbtn selbtn--sm" data-reffort="${esc(r.role)}" aria-haspopup="menu" aria-expanded="false"><span>${esc(r.effort || t("Авто"))}</span>${ic("chevrons-up-down")}</button>
      <button type="button" class="ib muted" data-rmenu="${esc(r.role)}" aria-haspopup="menu" aria-expanded="false" aria-label="${esc(t("Ещё"))}">${ic("ellipsis")}</button></div>`).join("");
  };
  const load = async () => { [data, skills] = await Promise.all([api.listRoles(), api.listSkills().catch(() => [])]); paint(); };
  const first = load();
  const save = async (r, patch) => {
    const body = { provider: r.provider, model: r.model, effort: r.effort || null, tools: r.tools, skills: r.skills ?? null, instructions: r.instructions || "", enabled: r.enabled !== false, ...patch };
    if (!body.provider || !body.model) { toast(t("Сначала выберите модель"), { error: true }); return; }
    try { await api.saveRole(r.role, body); toast(t("{role}: сохранено", { role: roleName(r.role) })); await load(); } catch (err) { toast(errorText(err), { error: true }); }
  };
  box.addEventListener("click", async (e) => {
    const rm = e.target.closest("[data-rmodel]");
    if (rm) {
      const r = data.find((x) => x.role === rm.dataset.rmodel);
      const sub = modelsSubmenu((provider, model) => save(r, { provider, model }), `${r.provider}:${r.model}`);
      openMenu(rm, sub.html(), { ...sub, placement: "bottom", align: "start", width: 340 });
      return;
    }
    const re = e.target.closest("[data-reffort]");
    if (re) {
      const r = data.find((x) => x.role === re.dataset.reffort);
      const sub = effortSubmenu(() => r.effort || "auto", (v) => save(r, { effort: v === "auto" ? null : v }));
      openMenu(re, sub.html(), { ...sub, placement: "bottom", align: "start" });
      return;
    }
    const mn = e.target.closest("[data-rmenu]");
    if (mn) {
      const r = data.find((x) => x.role === mn.dataset.rmenu);
      openMenu(mn, mi({ icon: "settings", label: t("Инструменты, скиллы, инструкции…"), cmd: "edit" }) + mi({ icon: "rotate-cw", label: t("Сбросить (вернуть автоподбору)"), cmd: "reset" }), {
        placement: "bottom", align: "end", width: 280, label: roleName(r.role),
        onSelect: async (cmd) => {
          closeAll(false);
          if (cmd === "reset") { try { await api.resetRole(r.role); toast(t("Роль сброшена")); await load(); } catch (err) { toast(errorText(err), { error: true }); } }
          if (cmd === "edit") editRole(r, skills, save);
        },
      });
      return;
    }
    const auto = e.target.closest("[data-auto]");
    if (auto) {
      auto.disabled = true;
      const note = $("[data-auto-note]", box);
      const rank = $("[data-rank]", box);
      note.textContent = t("Смотрю модели и проверяю лучшие…");
      try {
        let job = await api.autoRoles(true);
        while (job.running) {
          note.textContent = t("Проверено моделей: {c}, рабочих: {w}…", { c: job.checked, w: job.working });
          await sleep(2000);
          job = await api.autoRolesStatus();
        }
        if (job.error) throw new Error(job.error);
        const res = job.result;
        if (!res.assignments.length) { note.textContent = res.candidates ? t("Ни одна проверенная модель не смогла вызвать инструмент.") : t("Нет моделей: добавьте ключ в котёл."); return; }
        note.textContent = t("Модели назначены (из {n})", { n: res.candidates });
        rank.hidden = false;
        rank.innerHTML = `<h3>${esc(t("Рейтинг"))}</h3><div class="tblwrap"><table class="tbl"><thead><tr><th>${esc(t("Модель"))}</th><th>${esc(t("Агрегатор"))}</th><th>${esc(t("Сила"))}</th><th>$/1M</th><th>${esc(t("Проверка"))}</th></tr></thead><tbody>${res.ranking.slice(0, 15).map((m) => `<tr><td class="mono">${esc(m.model)}</td><td>${esc(m.provider)}</td><td class="num">${esc(m.score)}</td><td class="num">${m.price_out != null ? esc(m.price_out.toFixed(2)) : "—"}</td><td>${m.works === true ? "✓" : m.works === false ? `✗ ${esc(m.check || "")}` : "—"}</td></tr>`).join("")}</tbody></table></div>`;
        await load();
      } catch (err) { note.textContent = errorText(err); } finally { auto.disabled = false; }
    }
  });
  await first;
}

const TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "Bash", "WebSearch", "WebFetch", "TodoWrite", "Skill", "SendFile", "Screenshot", "Task"];

function editRole(r, skills, save) {
  dialog(roleName(r.role), (body, close) => {
    const all = r.skills === null || r.skills === undefined;
    body.innerHTML = `<form class="dlg-form"><div class="lbl">${esc(t("Инструменты"))}</div><div class="checks">${TOOLS.map((x) => `<label class="check"><input type="checkbox" value="${x}" data-tool ${(r.tools || []).includes(x) ? "checked" : ""}><span class="mono">${x}</span></label>`).join("")}</div>
      ${skills.length ? `<div class="lbl">${esc(t("Скиллы"))}</div><div class="checks">${skills.map((s) => `<label class="check" title="${esc(s.description || "")}"><input type="checkbox" value="${esc(s.name)}" data-skill ${all || r.skills.includes(s.name) ? "checked" : ""}><span class="mono">${esc(s.name)}</span></label>`).join("")}</div>` : ""}
      <label class="lbl">${esc(t("Свои инструкции роли"))}<textarea class="input input--full input--area" rows="4">${esc(r.instructions || "")}</textarea></label>
      <div class="dlg-acts"><button type="button" class="btn" data-no>${esc(t("Отмена"))}</button><button type="submit" class="btn btn--primary">${esc(t("Сохранить"))}</button></div></form>`;
    $("[data-no]", body).onclick = () => close();
    $("form", body).addEventListener("submit", async (e) => {
      e.preventDefault();
      const chosen = $$("[data-skill]", body).filter((x) => x.checked).map((x) => x.value);
      await save(r, { tools: $$("[data-tool]", body).filter((x) => x.checked).map((x) => x.value),
        skills: chosen.length === skills.length ? null : chosen, instructions: $("textarea", body).value });
      close(true);
    });
  }, { width: 560 });
}

// ------------------------------------------------------------------ engine

async function engine(box) {
  const paint = (e) => {
    const opts = [["auto", "Авто", "Claude Code, если он установлен на сервере и ведущая модель подходит; иначе встроенный движок.", "рекомендуется"],
      ["claude_code", "Claude Code", e.installed ? t("Установлен на сервере: версия {v}. Те же инструменты, суб-агенты и скиллы, что у Claude; ключи из котла, модели из ролей.", { v: e.version || "?" }) : t("Не установлен на сервере (см. инструкцию в документации)."), ""],
      ["native", "Встроенный", "Агентный цикл AIDD на сервере. Работает без установки, модели — через котёл ключей.", ""]];
    box.innerHTML = `<h1>${esc(t("Движок"))}</h1><p class="lead">${esc(t("Чем выполняются шаги агентов: чтение и правка файлов, команды, скриншоты. Всё работает на сервере AIDD."))}</p>
      <div class="radio-list" role="radiogroup" aria-label="${esc(t("Движок"))}" data-testid="engine">${opts.map((o) => `<button type="button" class="radio" role="radio" aria-checked="${e.engine === o[0]}" data-engine="${o[0]}" ${o[0] === "claude_code" && !e.installed ? 'aria-disabled="true"' : ""}><span class="dot"></span><span><span class="t">${esc(t(o[1]))}</span>${o[3] ? `<span class="pill pill--neutral tag">${esc(t(o[3]))}</span>` : ""}<div class="d">${esc(t(o[2]))}</div></span></button>`).join("")}</div>
      <p class="muted small mt">${esc(e.active === "claude_code" ? t("Сейчас работает: Claude Code") : t("Сейчас работают встроенные агенты"))}</p>`;
  };
  paint(await api.getEngine());
  box.addEventListener("click", async (ev) => {
    const b = ev.target.closest("[data-engine]");
    if (!b || b.getAttribute("aria-disabled") === "true") return;
    try { paint(await api.setEngine(b.dataset.engine)); $(`[data-engine="${b.dataset.engine}"]`, box)?.focus(); } catch (err) { toast(errorText(err), { error: true }); }
  });
}

// ------------------------------------------------------------------ GitHub

const TOKEN_URL = "https://github.com/settings/personal-access-tokens/new";
function ghMessage(message) {
  const map = [[/^OK/, "Сервер может коммитить в этот репозиторий."], [/^Read-only/, "Доступ только на чтение: дайте токену Contents и Pull requests — Read and write."],
    [/empty/, "Репозиторий пустой: создайте в нём README (любой первый коммит)."], [/not found|no access/i, "Репозиторий не найден или токен не имеет к нему доступа."],
    [/rejected the token/, "GitHub отклонил токен (истёк или отозван). Подключите новый."]];
  const hit = map.find(([re]) => re.test(message || ""));
  return hit ? t(hit[1]) : message;
}

async function github(box) {
  const st = await api.githubStatus();
  box.innerHTML = `<h1>GitHub</h1><p class="lead">${esc(t("Сессия в репозитории работает в своей ветке aidd/chat-N: сервер коммитит после каждого хода и открывает пул-реквест по кнопке."))}</p>`
    + (st.connected
      ? `<div class="rows"><div class="srow"><span class="avatar avatar--lg">${esc((st.login || "G").slice(0, 1).toUpperCase())}</span><div class="txt"><div class="t" data-testid="gh-status">${esc(st.login || "GitHub")}</div><div class="d">${esc(t("Токен"))} ${esc(st.token_hint || "")}</div></div><div class="ctl"><button type="button" class="btn" data-off>${esc(t("Отключить"))}</button></div></div>
         <form class="srow" data-check><div class="txt"><div class="t">${esc(t("Проверить репозиторий"))}</div><div class="d" data-res>${esc(t("Сможет ли сервер коммитить в репозиторий"))}</div></div><div class="ctl"><input class="input mono" placeholder="owner/repo" required data-repo><button type="submit" class="btn">${esc(t("Проверить"))}</button></div></form></div>`
      : `<form class="rows" data-connect><div class="srow srow--col"><ol class="gh-steps"><li>${esc(t("Откройте"))} <a href="${TOKEN_URL}" target="_blank" rel="noopener noreferrer">${esc(t("создание fine-grained токена"))}</a>.</li><li>${esc(t("Repository access → Only select repositories → выберите репозитории."))}</li><li>${esc(t("Permissions → Repository: Contents, Pull requests, Workflows — Read and write; Actions — Read-only."))}</li><li>${esc(t("Скопируйте токен и вставьте сюда. Он хранится на сервере в зашифрованном виде."))}</li></ol></div>
         <div class="srow"><div class="txt"><div class="t">${esc(t("Токен"))}</div><div class="d pop-err err-text"></div></div><div class="ctl"><input class="input mono" type="password" autocomplete="off" placeholder="github_pat_…" required data-token><button type="submit" class="btn btn--primary">${esc(t("Подключить"))}</button></div></div></form>`);
  $("[data-connect]", box)?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try { const r = await api.githubConnect($("[data-token]", box).value.trim()); toast(t("GitHub подключён: {l}", { l: r.login })); await github(box); } catch (err) { $(".pop-err", box).textContent = errorText(err); }
  });
  $("[data-off]", box)?.addEventListener("click", async () => {
    if (!(await confirmBox(t("Отключить GitHub?"), t("Сессии в репозиториях не смогут коммитить и открывать PR."), t("Отключить")))) return;
    try { await api.githubDisconnect(); await github(box); } catch (err) { toast(errorText(err), { error: true }); }
  });
  $("[data-check]", box)?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const res = $("[data-res]", box);
    res.textContent = t("Проверяю…");
    try {
      const r = await api.githubRepoCheck($("[data-repo]", box).value.trim());
      res.innerHTML = `${r.ok ? `<span class="ok-text">✓</span>` : `<span class="err-text">✗</span>`} ${esc(ghMessage(r.message))}${r.default_branch ? ` · ${esc(t("основная ветка"))} <span class="mono">${esc(r.default_branch)}</span>` : ""}${r.ok && !r.actions ? ` · ${esc(t("для проверки сборки добавьте право Actions: Read-only"))}` : ""}`;
    } catch (err) { res.textContent = errorText(err); }
  });
}

// ------------------------------------------------------------------ profile, language, apps

function profile(box, ctx) {
  const me = ctx.me || {};
  box.innerHTML = `<h1>${esc(t("Профиль"))}</h1><p class="lead">${esc(t("Аккаунт на этом сервере AIDD."))}</p><div class="rows">
    <div class="srow"><span class="avatar avatar--lg">${esc((me.email || "?").slice(0, 1).toUpperCase())}</span><div class="txt"><div class="t" data-testid="me-email">${esc(me.email || "")}</div><div class="d">${esc(me.is_admin ? t("Администратор") : t("Пользователь"))}${me.created_at ? ` · ${esc(t("с {d}", { d: new Date(me.created_at).toLocaleDateString(t("ru-RU")) }))}` : ""}</div></div></div>
    ${"Notification" in window ? `<div class="srow"><div class="txt"><div class="t">${esc(t("Уведомления"))}</div><div class="d">${esc(t("Когда ход агентов завершился, а вкладка в фоне"))}</div></div><div class="ctl"><button type="button" class="btn" data-notif ${Notification.permission === "granted" ? "disabled" : ""}>${esc(Notification.permission === "granted" ? t("Включены") : t("Включить"))}</button></div></div>` : ""}
    <div class="srow"><div class="txt"><div class="t">${esc(t("Выйти"))}</div><div class="d">${esc(t("На этом устройстве"))}</div></div><div class="ctl"><button type="button" class="btn btn--danger" data-logout>${ic("log-out")}${esc(t("Выйти"))}</button></div></div></div>`;
  $("[data-notif]", box)?.addEventListener("click", async (e) => { const r = await Notification.requestPermission(); e.target.textContent = r === "granted" ? t("Включены") : t("Запрещены в браузере"); e.target.disabled = true; });
  $("[data-logout]", box).addEventListener("click", () => auth.logout());
}

function language(box, ctx) {
  box.innerHTML = `<h1>${esc(t("Язык"))}</h1><p class="lead">${esc(t("Язык интерфейса. Агенты отвечают на языке вашего сообщения."))}</p><div class="radio-list" role="radiogroup" aria-label="${esc(t("Язык"))}" data-testid="lang">${[["ru", "Русский"], ["en", "English"]].map((o) => `<button type="button" class="radio" role="radio" aria-checked="${lang() === o[0]}" data-lang="${o[0]}"><span class="dot"></span><span class="t">${o[1]}</span></button>`).join("")}</div>`;
  box.addEventListener("click", (e) => { const b = e.target.closest("[data-lang]"); if (b) { setLang(b.dataset.lang); ctx.rerender(); } });
}

async function apps(box) {
  const builds = await api.downloads().catch(() => []);
  const win = builds.find((b) => /win/i.test(b.name) && b.name.endsWith(".zip"));
  const apk = builds.find((b) => b.name.endsWith(".apk"));
  const desktop = Boolean(window.aiddDesktop);
  const android = Boolean(window.aiddAndroid);
  box.innerHTML = `<h1>${esc(t("Приложения"))}</h1><p class="lead">${esc(t("AIDD работает на сервере; приложения — окно к нему. Сессии, ключи и файлы одни и те же везде."))}</p><div class="rows">
    <div class="srow"><span class="app-ic">${ic("monitor-smartphone")}</span><div class="txt"><div class="t">${esc(t("Windows"))}</div><div class="d">${esc(desktop ? t("Вы сейчас в приложении для ПК.") : win ? t("Распакуйте архив и запустите AIDD.exe; при первом запуске укажите адрес сервера: {u}", { u: location.origin }) : t("Сборки на сервере пока нет: запустите deploy/build-desktop.sh на сервере."))}</div></div><div class="ctl">${win ? `<a class="btn btn--primary" href="${esc(win.url)}" download data-testid="download-win">${ic("download")}${esc(t("Скачать"))} · ${esc(sizeText(win.size))}</a>` : ""}${desktop ? `<button type="button" class="btn" data-server>${esc(t("Сменить сервер"))}</button>` : ""}</div></div>
    <div class="srow"><span class="app-ic">${ic("monitor-smartphone")}</span><div class="txt"><div class="t">${esc(t("Телефон"))}</div><div class="d">${esc(android ? t("Вы сейчас в приложении для Android.") : apk ? t("Android: скачайте AIDD.apk и установите (разрешите установку из этого источника). Или откройте {u} в браузере → меню → «Добавить на главный экран».", { u: `${location.origin}/app/` }) : t("Откройте {u} в браузере телефона → меню → «Добавить на главный экран». Откроется как приложение.", { u: `${location.origin}/app/` }))}</div></div><div class="ctl">${apk && !android ? `<a class="btn btn--primary" href="${esc(apk.url)}" download>${ic("download")}APK · ${esc(sizeText(apk.size))}</a>` : ""}${android ? `<button type="button" class="btn" data-server>${esc(t("Сменить сервер"))}</button>` : ""}${installPrompt && !android ? `<button type="button" class="btn" data-install>${esc(t("Установить"))}</button>` : ""}</div></div></div>`;
  $("[data-install]", box)?.addEventListener("click", async () => { installPrompt.prompt(); await installPrompt.userChoice; installPrompt = null; apps(box); });
  box.querySelectorAll("[data-server]").forEach((b) => b.addEventListener("click", () => (window.aiddDesktop || window.aiddAndroid).changeServer()));
}
