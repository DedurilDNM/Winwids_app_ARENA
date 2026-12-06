// The message box under a session: attachments, the text, send/stop, and the chips —
// repository and branch (a new session), model with «Мышление», work mode.

import { api } from "./api.js";
import { t } from "./i18n.js";
import { closeAll, mhead, mi, msearch, openMenu, replace, sep } from "./menu.js";
import { $, errorText, esc, h, ic, pref, sizeText, toast } from "./ui.js";

export const MODES = [["department", "Отдел", "ведущий раздаёт работу ролям"], ["single", "Один агент", "одна модель делает всё сама"],
  ["plan", "План", "только план, без изменений в файлах"],
  ["super", "Super agent", "план с критериями → утверждаете → команда сама строит, тестирует и проверяет"]];
export const EFFORTS = [["auto", "Авто", "как в настройках роли"], ["low", "low", "быстро, для простого"], ["medium", "medium", "обычные задачи"],
  ["high", "high", "сложные задачи"], ["xhigh", "xhigh", "очень сложные"], ["max", "max", "максимум размышлений, медленно"]];

const LONG_PASTE = 15000; // characters: a paste this long is attached as a file
const MAX_MESSAGE = 45000; // the server takes up to 50 000 characters in a message
const MAX_FILES = 10; // as the server: at most 10 files in a message…
const MAX_FILE_SIZE = 25 * 1024 * 1024; // …of up to 25 MB each
let modelsCache = null;
export async function allModels(force = false) {
  if (!force && modelsCache && Date.now() - modelsCache.at < 5 * 60 * 1000) return modelsCache.data;
  const data = (await api.allModels()).providers || [];
  modelsCache = { at: Date.now(), data };
  return data;
}
let reposCache = null;
async function repos(force = false) {
  if (!force && reposCache && Date.now() - reposCache.at < 2 * 60 * 1000) return reposCache.data;
  const data = (await api.githubRepos()).filter((r) => r.can_push);
  reposCache = { at: Date.now(), data };
  return data;
}

export const modelName = (value) => {
  if (!value || value === "auto") return t("Авто");
  const name = value.split(":").slice(1).join(":") || value;
  return name.length > 28 ? name.split("/").pop() : name;
};
const effortName = (e) => (!e || e === "auto" ? "" : e);
const modeName = (m) => t((MODES.find((x) => x[0] === m) || MODES[0])[1]);
const repoShort = (r) => (r ? r.split("/")[1] : t("Без репозитория"));

/** A list of every connected aggregator's models with a search box, inside a menu.
 *  onPick(provider, model). Used by the composer and by «Модели и роли». */
export function modelsSubmenu(onPick, current) {
  const SHOW = 80;
  return {
    width: 320, label: t("Другие модели"), focus: "search", customSearch: true,
    html: () => msearch(t("Найти модель")) + `<div class="mscroll" data-models><div class="mempty">${esc(t("Загружаю модели…"))}</div></div>`,
    onOpen: (el) => {
      const box = $("[data-models]", el);
      const input = $(".msearch input", el);
      let data = null;
      const paint = () => {
        if (!data) return;
        const raw = input.value.trim();
        const q = raw.toLowerCase();
        let html = "";
        let shown = 0;
        let hidden = 0;
        if (!data.length) html = `<a class="mi" href="#/settings/keys"><span class="t">${esc(t("Нет ключей: добавьте ключ в настройках"))}</span></a>`;
        data.forEach((p) => {
          const names = p.models.filter((m) => !q || m.toLowerCase().includes(q));
          if (p.error && !q) html += `<div class="mh">${esc(p.name)} · <span class="err-text">${esc(p.error)}</span></div>`;
          if (!names.length) return;
          html += `<div class="mh">${esc(p.name)}</div>`;
          for (const m of names) {
            if (shown >= SHOW) { hidden += 1; continue; }
            shown += 1;
            html += mi({ label: m, radio: true, checked: current === `${p.provider}:${m}`, cmd: "pick", arg: `${p.provider}:${m}`, testid: "model-option" });
          }
        });
        if (hidden) html += `<div class="mempty">${esc(t("ещё {n} — уточните поиск", { n: hidden }))}</div>`;
        if (q && data.length && !data.some((p) => p.models.some((m) => m.toLowerCase() === q))) {
          // a model the aggregator does not list: take the name as written
          for (const p of data) html += mi({ html: `${esc(t("Использовать «{name}»", { name: raw }))} <span class="muted">· ${esc(p.name)}</span>`, label: raw, cmd: "pick", arg: `${p.provider}:${raw}`, testid: "model-typed" });
        }
        if (!html) html = `<div class="mempty">${esc(t("Ничего не найдено"))}</div>`;
        box.innerHTML = html;
      };
      input.addEventListener("input", paint);
      allModels().then((d) => { data = d; paint(); replace(el); }).catch((e) => { box.innerHTML = `<div class="mempty">${esc(errorText(e))}</div>`; });
    },
    onSelect: (cmd, arg) => { if (cmd === "pick") { const [provider, ...rest] = arg.split(":"); onPick(provider, rest.join(":")); } },
  };
}

export function effortSubmenu(current, onPick) {
  return {
    width: 250, label: t("Мышление"),
    html: () => mhead(t("Мышление")) + EFFORTS.map((e) => mi({ html: `${esc(t(e[1]))} <span class="muted">· ${esc(t(e[2]))}</span>`, label: e[1], radio: true, checked: (current() || "auto") === e[0], cmd: "effort", arg: e[0], testid: "effort-option" })).join(""),
    onSelect: (cmd, arg) => { if (cmd === "effort") onPick(arg); },
  };
}

/**
 * opts: chat (the chat or null for a new session), draftKey, onSend(payload) → Promise,
 * onStop(), placeholder. Returns {el, setRunning, focus, clear}.
 */
export function composer(opts) {
  const isNew = !opts.chat;
  const cfg = {
    mode: pref.get("mode", "department"),
    model: pref.get("model", "auto"),
    effort: pref.get("effort", "auto"),
    repo: isNew ? pref.get("repo", "") || null : opts.chat.repo,
    branch: isNew ? pref.get("branch", "") || null : opts.chat.branch,
  };
  let running = false;
  let busy = false;
  let files = [];
  const el = h(`<div class="composer-dock" id="dock">
    <div class="composer">
      <div class="att-chips" hidden></div>
      <div class="composer-row">
        <button type="button" class="ib" data-act="attach" aria-label="${esc(t("Прикрепить файлы"))}" data-tip="${esc(t("Прикрепить файлы"))}">${ic("plus")}</button>
        <input type="file" multiple hidden data-testid="attach-input">
        <textarea id="prompt" rows="1" placeholder="${esc(opts.placeholder)}" aria-label="${esc(t("Сообщение агентам"))}" data-testid="chat-input"></textarea>
        <span class="send-slot"></span>
      </div>
    </div>
    <div class="chips"><div class="grp grp--repo"></div><div class="grp grp--model"></div></div>
  </div>`);
  const ta = $("textarea", el);
  const picker = $("input[type=file]", el);
  const attChips = $(".att-chips", el);
  const slot = $(".send-slot", el);

  const fit = () => { ta.style.height = "auto"; ta.style.height = `${Math.min(ta.scrollHeight, innerHeight * 0.4)}px`; };
  const saveDraft = () => { if (ta.value.trim()) pref.set(opts.draftKey, ta.value); else pref.del(opts.draftKey); };
  ta.value = pref.get(opts.draftKey, "");
  ta.addEventListener("input", () => { fit(); saveDraft(); paintSend(); });
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229 && !matchMedia("(hover: none)").matches) {
      e.preventDefault();
      if (!running) send();
    }
  });
  /** Adds files from the picker, a drop or a paste, within the server's limits; says what was left out. */
  function addFiles(list) {
    const big = [];
    let over = 0;
    for (const f of list) {
      if (f.size > MAX_FILE_SIZE) { big.push(f.name); continue; }
      if (files.length >= MAX_FILES) { over += 1; continue; }
      files.push(f);
    }
    if (big.length) toast(t("Больше 25 МБ, не приложено: {names}", { names: big.join(", ") }), { error: true });
    if (over) toast(t("Можно приложить не больше {n} файлов", { n: MAX_FILES }), { error: true });
    paintFiles();
    paintSend();
  }
  picker.addEventListener("change", () => { addFiles([...picker.files]); picker.value = ""; });
  // a long pasted text becomes an attached .txt (as in Claude): the agents read it as a file,
  // and a message stays within the server's limit
  const textFile = (text) => new File([text], `${t("Вставленный текст")} ${files.length + 1}.txt`, { type: "text/plain" });
  ta.addEventListener("paste", (e) => {
    const pasted = [...(e.clipboardData?.files || [])];
    if (pasted.length) { // a screenshot or files copied in the file manager
      e.preventDefault();
      addFiles(pasted.map((f, i) => (/^image\.\w+$/.test(f.name) && f.type.startsWith("image/")
        ? new File([f], `${t("Скриншот")} ${files.length + i + 1}.${f.name.split(".").pop()}`, { type: f.type }) : f)));
      return;
    }
    const text = e.clipboardData?.getData("text/plain") || "";
    if (text.length < LONG_PASTE || files.length >= MAX_FILES) return;
    e.preventDefault();
    files = [...files, textFile(text)];
    paintFiles();
    paintSend();
    toast(t("Длинный текст приложен файлом"));
  });

  // drag and drop: files dropped anywhere on the page while this message box is on it are attached.
  // The listeners are on the window and go away by themselves once the box is gone.
  const zone = h(`<div class="drop-zone" hidden data-testid="drop-zone"><div class="drop-in">${ic("upload")}<div class="t">${esc(t("Отпустите, чтобы приложить файлы"))}</div><div class="muted">${esc(t("до {n} файлов, до 25 МБ каждый", { n: MAX_FILES }))}</div></div></div>`);
  let depth = 0;
  let hideTimer = 0;
  const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
  const hide = () => { depth = 0; zone.hidden = true; clearTimeout(hideTimer); };
  const dnd = {
    dragenter: (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      depth += 1;
      if (!zone.isConnected) document.body.appendChild(zone);
      zone.hidden = false;
    },
    dragover: (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
      zone.hidden = false;
      clearTimeout(hideTimer); // a drag that left the window without dragleave (Safari): hide after a pause
      hideTimer = setTimeout(hide, 400);
    },
    dragleave: (e) => { if (!hasFiles(e)) return; depth -= 1; if (depth <= 0) hide(); },
    drop: (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault(); // or the browser opens the file instead of the page
      hide();
      const items = [...(e.dataTransfer.items || [])];
      const dirs = items.filter((it) => it.kind === "file" && it.webkitGetAsEntry?.()?.isDirectory).length;
      const list = [...e.dataTransfer.files].filter((f, i) => !(items[i]?.webkitGetAsEntry?.()?.isDirectory));
      if (dirs) toast(t("Папки не прикладываются: перетащите сами файлы"), { error: true });
      if (list.length) { addFiles(list); if (!matchMedia("(hover: none)").matches) ta.focus(); }
    },
  };
  const onDnd = (e) => {
    if (!el.isConnected) { // the view was closed: stop listening
      for (const k of Object.keys(dnd)) removeEventListener(k, onDnd, true);
      hide();
      zone.remove();
      return;
    }
    dnd[e.type](e);
  };
  for (const k of Object.keys(dnd)) addEventListener(k, onDnd, true);

  function paintFiles() {
    attChips.hidden = !files.length;
    attChips.innerHTML = files.map((f, i) => `<span class="fchip" data-testid="att-chip">${ic(f.type?.startsWith("image/") ? "image" : "file", "icon--sm")}<span class="t">${esc(f.name)}</span><span class="muted">${esc(sizeText(f.size))}</span><button type="button" class="x" data-unfile="${i}" aria-label="${esc(t("Убрать"))}">${ic("x", "icon--xs")}</button></span>`).join("");
  }

  function paintSend() {
    let html;
    if (running) html = `<button type="button" class="send send--stop" data-stop aria-label="${esc(t("Остановить"))}" data-tip="${esc(t("Остановить"))}" data-testid="stop">${ic("square", "icon--xs")}</button>`;
    else html = `<button type="button" class="send" data-send aria-label="${esc(t("Отправить"))}" data-tip="${esc(t("Отправить · Enter"))}" data-testid="send" ${(ta.value.trim() || files.length) && !busy ? "" : "disabled"}>${busy ? ic("loader-circle", "spin") : ic("arrow-up")}</button>`;
    if (slot.dataset.k !== html) { slot.innerHTML = html; slot.dataset.k = html; }
  }

  function paintChips() {
    const left = $(".grp--repo", el);
    if (isNew) {
      left.innerHTML = `<button type="button" class="chip" data-chip="repo" aria-haspopup="menu" aria-expanded="false" data-tip="${esc(t("Репозиторий"))}" data-testid="repo-btn">${ic("book")}<span class="lbl">${esc(repoShort(cfg.repo))}</span>${ic("chevron-down", "chev")}</button>`
        + (cfg.repo ? `<button type="button" class="chip" data-chip="branch" aria-haspopup="menu" aria-expanded="false" data-tip="${esc(t("Ветка, от которой начать"))}" data-testid="branch-btn">${ic("git-branch")}<span class="lbl mono">${esc(cfg.branch || t("основная"))}</span></button>` : "");
    } else if (opts.chat.repo) {
      left.innerHTML = `<span class="chip chip--static" data-tip="${esc(opts.chat.repo)}">${ic("book")}<span class="lbl">${esc(repoShort(opts.chat.repo))}</span></span><span class="chip chip--static" data-tip="${esc(t("Рабочая ветка"))}">${ic("git-branch")}<span class="lbl mono">${esc(opts.chat.branch || "")}</span></span>`;
    } else left.innerHTML = "";
    $(".grp--model", el).innerHTML = `<button type="button" class="chip" data-chip="model" aria-haspopup="menu" aria-expanded="false" data-tip="${esc(t("Модель и мышление"))}" data-testid="model-btn"><span class="lbl">${esc(modelName(cfg.model))}</span>${effortName(cfg.effort) ? ` <span class="sub">${esc(cfg.effort)}</span>` : ""}${ic("chevron-down", "chev")}</button>`
      + `<button type="button" class="chip" data-chip="mode" aria-haspopup="menu" aria-expanded="false" data-tip="${esc(t("Режим работы"))}" data-testid="mode-btn"><span class="lbl">${esc(modeName(cfg.mode))}</span>${ic("chevron-down", "chev")}</button>`;
  }

  const setModel = (value) => {
    cfg.model = value;
    pref.set("model", value);
    if (value !== "auto") {
      const recent = pref.json("recentModels", []).filter((x) => x !== value);
      recent.unshift(value);
      pref.setJson("recentModels", recent.slice(0, 3));
    }
    paintChips();
  };
  const setEffort = (value) => { cfg.effort = value; pref.set("effort", value); paintChips(); };

  function modelMenu(anchor) {
    const recent = pref.json("recentModels", []);
    const pick = (v) => { setModel(v); closeAll(true); };
    const keys = ["auto", ...recent];
    openMenu(anchor, mhead(t("Модель · эта сессия"))
      + mi({ html: `${esc(t("Авто"))} <span class="muted">· ${esc(t("модели ролей"))}</span>`, label: "auto", radio: true, checked: cfg.model === "auto", cmd: "model", arg: "auto", kbd: "1", testid: "model-auto" })
      + recent.map((m, i) => mi({ label: modelName(m), radio: true, checked: cfg.model === m, cmd: "model", arg: m, kbd: String(i + 2) })).join("")
      + (cfg.model !== "auto" && !recent.includes(cfg.model) ? mi({ label: modelName(cfg.model), radio: true, checked: true, cmd: "model", arg: cfg.model }) : "")
      + sep + mi({ label: t("Мышление"), sub: "effort", r: esc(cfg.effort === "auto" ? t("Авто") : cfg.effort), testid: "effort-item" })
      + mi({ label: t("Другие модели"), sub: "more", testid: "more-models" })
      + sep + mi({ icon: "users", label: t("Модели и роли…"), cmd: "roles" }), {
      placement: "top", align: "end", width: 280, label: t("Модель"),
      hotkeys: Object.fromEntries(keys.map((k, i) => [String(i + 1), () => pick(k)])),
      onSelect: (cmd, arg) => {
        if (cmd === "model") { pick(arg); return true; }
        if (cmd === "roles") location.hash = "#/settings/roles";
        return undefined;
      },
      sub: {
        effort: effortSubmenu(() => cfg.effort, (v) => setEffort(v)),
        more: modelsSubmenu((provider, name) => setModel(`${provider}:${name}`), cfg.model),
      },
    });
  }

  function modeMenu(anchor) {
    openMenu(anchor, mhead(t("Режим работы")) + MODES.map((m) => mi({ html: `${esc(t(m[1]))} <span class="muted">— ${esc(t(m[2]))}</span>`, label: m[1], radio: true, checked: cfg.mode === m[0], cmd: "mode", arg: m[0], testid: "mode-option" })).join(""), {
      placement: "top", align: "end", width: 380, label: t("Режим работы"),
      onSelect: (cmd, arg) => { cfg.mode = arg; pref.set("mode", arg); paintChips(); },
    });
  }

  function repoMenu(anchor) {
    const base = msearch(t("Найти репозиторий…"), `<button type="button" class="ib" data-cmd="refresh" data-tip="${esc(t("Обновить список"))}" aria-label="${esc(t("Обновить список"))}">${ic("rotate-cw", "icon--xs")}</button><button type="button" class="ib" data-cmd="gh" data-tip="${esc(t("GitHub"))}" aria-label="${esc(t("GitHub"))}">${ic("settings", "icon--xs")}</button>`);
    const fill = async (el, force) => {
      const box = $("[data-repos]", el);
      try {
        const list = await repos(force);
        const cur = cfg.repo;
        box.innerHTML = (cur ? mi({ label: cur, radio: true, checked: true, cmd: "repo", arg: cur, x: "unrepo", text: cur }) + sep : "")
          + list.filter((r) => r.full_name !== cur).map((r) => mi({ html: `${esc(r.full_name)}${r.private ? ` <span class="muted">· ${esc(t("приватный"))}</span>` : ""}`, label: r.full_name, cmd: "repo", arg: r.full_name, text: r.full_name, testid: "repo-option" })).join("")
          + `<div class="mempty" hidden>${esc(t("Ничего не найдено"))}</div>`;
        if (!list.length && !cur) box.innerHTML = `<div class="mempty">${esc(t("Нет репозиториев с правом записи"))}</div>`;
      } catch (e) {
        box.innerHTML = e.status === 409 ? mi({ icon: "git-pull-request", label: t("Подключить GitHub…"), cmd: "gh" }) : `<div class="mempty">${esc(errorText(e))}</div>`;
      }
      replace(el);
    };
    openMenu(anchor, base + `<div class="mscroll" data-repos><div class="mempty">${esc(t("Загружаю…"))}</div></div>` + sep
      + mi({ label: t("Без репозитория"), cmd: "unrepo", radio: true, checked: !cfg.repo, testid: "repo-none" }), {
      placement: "top", align: "start", width: 300, label: t("Репозиторий"), focus: "search",
      onOpen: (el) => fill(el, false),
      onSelect: (cmd, arg, item) => {
        if (cmd === "repo") { cfg.repo = arg; cfg.branch = null; pref.set("repo", arg); pref.del("branch"); paintChips(); }
        if (cmd === "unrepo") { cfg.repo = null; cfg.branch = null; pref.del("repo"); pref.del("branch"); paintChips(); }
        if (cmd === "refresh") { const svg = item.querySelector("svg"); svg.classList.add("spin"); fill(item.closest(".menu"), true).then(() => svg.classList.remove("spin")); return true; }
        if (cmd === "gh") location.hash = "#/settings/github";
        return undefined;
      },
    });
  }

  function branchMenu(anchor) {
    openMenu(anchor, msearch(t("Найти ветку…")) + `<div class="mscroll" data-branches><div class="mempty">${esc(t("Загружаю…"))}</div></div>`, {
      placement: "top", align: "start", width: 260, label: t("Ветка"), focus: "search",
      onOpen: async (el) => {
        const box = $("[data-branches]", el);
        try {
          const [list, all] = await Promise.all([api.githubBranches(cfg.repo), repos()]);
          const def = all.find((r) => r.full_name === cfg.repo)?.default_branch;
          const sorted = [...list].sort((a, b) => (a === def ? -1 : b === def ? 1 : a.localeCompare(b)));
          const cur = cfg.branch || def;
          box.innerHTML = sorted.map((b) => mi({ html: `<span class="mono">${esc(b)}</span>${b === def ? ` <span class="muted">· ${esc(t("основная"))}</span>` : ""}`, label: b, radio: true, checked: cur === b, cmd: "branch", arg: b, text: b })).join("")
            + `<div class="mempty" hidden>${esc(t("Ветки не найдены"))}</div>`;
        } catch (e) {
          box.innerHTML = `<div class="mempty">${esc(errorText(e))}</div>`;
        }
        replace(el);
      },
      onSelect: (cmd, arg) => { cfg.branch = arg; pref.set("branch", arg); paintChips(); },
    });
  }

  el.addEventListener("click", (e) => {
    const chip = e.target.closest("[data-chip]");
    if (chip) {
      if (chip.getAttribute("aria-expanded") === "true") { closeAll(true); return; }
      const k = chip.dataset.chip;
      if (k === "model") modelMenu(chip);
      if (k === "mode") modeMenu(chip);
      if (k === "repo") repoMenu(chip);
      if (k === "branch") branchMenu(chip);
      return;
    }
    if (e.target.closest('[data-act="attach"]')) picker.click();
    const un = e.target.closest("[data-unfile]");
    if (un) { files.splice(Number(un.dataset.unfile), 1); paintFiles(); paintSend(); }
    if (e.target.closest("[data-send]")) send();
    if (e.target.closest("[data-stop]")) opts.onStop?.();
  });

  async function send() {
    let prompt = ta.value.trim();
    if ((!prompt && !files.length) || busy || running) return;
    if (prompt.length > MAX_MESSAGE) { // typed or dropped in another way: send the text as a file
      files = [...files, textFile(prompt)].slice(0, MAX_FILES);
      prompt = t("Текст задачи — в приложенном файле.");
    }
    if (!prompt) prompt = t("Посмотри приложенные файлы.");
    busy = true;
    paintSend();
    try {
      await opts.onSend({
        prompt, files, mode: cfg.mode, model: cfg.model === "auto" ? null : cfg.model,
        effort: cfg.effort === "auto" ? null : cfg.effort,
        repo: isNew ? cfg.repo : undefined, base_branch: isNew && cfg.repo ? cfg.branch : undefined,
      });
      ta.value = "";
      pref.del(opts.draftKey);
      files = [];
      paintFiles();
      fit();
    } catch (err) {
      toast(errorText(err), { error: true });
    } finally {
      busy = false;
      paintSend();
    }
  }

  paintChips();
  paintSend();
  if (ta.value) requestAnimationFrame(fit);
  return {
    el,
    setRunning(v) { running = v; paintSend(); },
    focus() { if (!matchMedia("(hover: none)").matches) ta.focus(); },
    setText(v) { ta.value = v; fit(); saveDraft(); paintSend(); },
  };
}
