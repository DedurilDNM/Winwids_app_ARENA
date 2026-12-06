// A session: the empty screen of a new one (engine + server) and the session itself —
// the lead's text, the plan, every step as a line (open it for the diff or the output),
// sub-agents as blocks, files the department shows, the changes panel and the PR.

import { api } from "../api.js";
import { roleName, t, tn } from "../i18n.js";
import { closeAll, mi, openMenu, sep } from "../menu.js";
import { composer } from "../composer.js";
import { $, $$, confirmBox, copyText, diffHTML, diffLinesHTML, errorText, esc, h, ic, markdown, mmss, narrow, promptBox, saveBlob, sizeText, toast } from "../ui.js";

const KIND = { html: ["Прототип", "file-code"], image: ["Изображение", "image"], pdf: ["PDF", "file-text"], sheet: ["Таблица", "table"],
  document: ["Документ Word", "file-text"], slides: ["Презентация", "file-text"], text: ["Текст", "file-text"], file: ["Файл", "file"] };
const HIDDEN_TOOLS = new Set(["Task", "Agent", "TodoWrite"]);
const ATTACH_MARK = "\n\nПриложенные файлы (в папке проекта):";

const Mascot = () => window.Mascot;
const stIcon = (s) => (s === "ok" ? ic("check", "st") : s === "err" ? ic("x", "st") : ic("loader-circle", "st spin"));
const delta = (a, d) => `<span class="delta"><span class="add">+${a || 0}</span>${d ? ` <span class="del">−${d}</span>` : ""}</span>`;
const copyBtn = () => `<button type="button" class="ib muted" data-copy aria-label="${esc(t("Копировать"))}" data-tip="${esc(t("Копировать"))}">${ic("copy")}</button>`;
const splitPath = (p) => { const i = p.lastIndexOf("/"); return `<span class="dir">${esc(p.slice(0, i + 1))}</span>${esc(p.slice(i + 1))}`; };

// ------------------------------------------------------------------ new session

export async function renderNew(view, ctx) {
  ctx.setTitle(t("Новая сессия"));
  view.innerHTML = `<div class="empty"><div class="env-wrap"><div class="env" data-testid="engine-box">
      <div class="mh">${esc(t("Движок"))}</div>
      <div role="radiogroup" aria-label="${esc(t("Движок"))}" data-engines><div class="mempty">${esc(t("Загружаю…"))}</div></div>
      <div class="msep" role="separator"></div>
      <div class="env-server" data-tip="${esc(t("Все сессии выполняются на сервере AIDD"))}">${ic("server")}<span class="t">${esc(t("Сервер AIDD"))}</span><span class="muted">· ${esc(location.host)}</span></div>
    </div></div></div>`;
  const wrap = $(".env-wrap", view);
  if (Mascot()) wrap.prepend(Mascot().create({ size: 48, state: "idle" }));
  const box = $("[data-engines]", view);
  const paintEngine = (e) => {
    const opts = [["auto", "Авто", "Claude Code, если установлен; иначе встроенный", "sparkles"], ["claude_code", "Claude Code", e.installed ? `${t("версия")} ${e.version || ""}` : t("не установлен на сервере"), "square-terminal"],
      ["native", "Встроенный", "агенты AIDD на сервере", "cpu"]];
    box.innerHTML = opts.map(([id, label, sub, icon]) => `<button type="button" class="mi" role="radio" tabindex="0" aria-checked="${e.engine === id}" data-engine="${id}" ${id === "claude_code" && !e.installed ? 'aria-disabled="true"' : ""} data-tip="${esc(t(sub))}">${ic(icon === "sparkles" ? "cpu" : icon)}<span class="t">${esc(t(label))}</span><span class="r">${id === "auto" && e.engine === "auto" ? `<span class="muted">${esc(e.active === "claude_code" ? "Claude Code" : t("Встроенный"))}</span>` : ""}${ic("check", "check")}</span></button>`).join("");
  };
  try { paintEngine(await api.getEngine()); } catch (e) { box.innerHTML = `<div class="mempty">${esc(errorText(e))}</div>`; }
  box.addEventListener("click", async (ev) => {
    const b = ev.target.closest("[data-engine]");
    if (!b || b.getAttribute("aria-disabled") === "true") return;
    try { paintEngine(await api.setEngine(b.dataset.engine)); } catch (e) { toast(errorText(e), { error: true }); }
  });
  box.addEventListener("keydown", (ev) => {
    const list = $$("[data-engine]", box);
    const i = list.indexOf(document.activeElement);
    if (ev.key === "ArrowDown") { ev.preventDefault(); (list[i + 1] || list[0]).focus(); }
    if (ev.key === "ArrowUp") { ev.preventDefault(); (list[i - 1] || list[list.length - 1]).focus(); }
  });

  const c = composer({
    chat: null, draftKey: "draft.new", placeholder: narrow() ? t("Опишите задачу") : t("Опишите задачу или задайте вопрос"),
    onSend: async (p) => {
      const body = { prompt: p.prompt, mode: p.mode, model: p.model, effort: p.effort };
      if (p.repo) body.repo = p.repo;
      if (p.repo && p.base_branch) body.base_branch = p.base_branch;
      const chat = await api.createChat(body, p.files);
      ctx.refreshChats();
      setTimeout(() => ctx.go(`#/chat/${chat.id}`), 0);
    },
  });
  view.appendChild(c.el);
  c.focus();
  return () => {};
}

// ------------------------------------------------------------------ one turn

class Turn {
  constructor(data, sv) {
    this.id = data.id;
    this.sv = sv; // the session view
    this.done = false;
    this.agents = {};
    this.steps = {};
    this.plan = null;
    this.leadSteps = null;
    this.lastLeadText = null;
    this.startedAt = Date.parse(data.started_at || data.created_at) || Date.now();
    const [text, attached] = String(data.prompt).split(ATTACH_MARK);
    const names = (attached || "").split("\n").map((l) => l.replace(/^- /, "").trim()).filter(Boolean);
    this.userText = text;
    this.el = h(`<div class="turn" data-testid="turn" data-run="${data.id}"><div class="msg-user-wrap"><div class="msg-user">${esc(text)}${names.length ? `<div class="user-files">${names.map((n) => `<span class="fchip">${ic("file", "icon--sm")}<span class="t">${esc(n)}</span></span>`).join("")}</div>` : ""}</div><div class="msg-acts" data-copy-src="user">${copyBtn()}</div></div></div>`);
    this.el.addEventListener("click", (e) => { const b = e.target.closest("[data-copy]"); if (b) this.copy(b); });
  }

  // the raw text (markdown) behind a copy button: the user's message or the lead's final answer
  async copy(btn) {
    const src = btn.closest("[data-copy-src]")?.dataset.copySrc;
    const text = src === "user" ? this.userText : this.lastLeadRaw;
    if (!text) return;
    if (!(await copyText(text))) { toast(t("Не удалось скопировать"), { error: true }); return; }
    clearTimeout(btn._t);
    btn.innerHTML = ic("check");
    btn.dataset.tip = t("Скопировано");
    btn.classList.add("copied");
    btn._t = setTimeout(() => { btn.innerHTML = ic("copy"); btn.dataset.tip = t("Копировать"); btn.classList.remove("copied"); }, 1500);
  }

  put(node) {
    this.el.appendChild(node);
    if (!node.classList.contains("steps")) this.leadSteps = null;
    return node;
  }

  note(text, icon = "info", cls = "") { return this.put(h(`<div class="notice ${cls}">${ic(icon)}<span>${esc(text)}</span></div>`)); }

  stepsFor(agentId) {
    const a = this.agents[agentId];
    if (a) return a.steps;
    if (!this.leadSteps) this.leadSteps = this.put(h(`<div class="steps"></div>`));
    return this.leadSteps;
  }

  roleOf(agentId) { return this.agents[agentId]?.role || (agentId === "lead" ? "Orchestrator" : ""); }

  apply(e, live) {
    const d = e.data || {};
    const a = this.agents[e.agent_id];
    if (e.type === "waiting") {
      if (live) this.sv.setLive({ state: "thinking", text: t("{role} ждёт ответ модели {model}", { role: roleName(d.role || this.roleOf(e.agent_id)), model: d.model || "" }), at: Date.parse(e.at) || Date.now() });
      return;
    }
    if (e.type === "agent_start") {
      if (e.agent_id === "lead") { this.leadModel = d.model; return; }
      const block = h(`<section class="agent" data-open="true" data-testid="agent"><button type="button" class="agent-head" aria-expanded="true">${ic("chevron-right", "icon--sm chev")}<span class="role">${esc(roleName(d.role))}</span><span class="task">${esc(d.description || "")}</span><span class="model">${esc(d.model || "")}</span><span class="status" data-s="run">${ic("loader-circle", "icon--sm spin")}${esc(t("работает"))}</span></button><div class="agent-body"><div class="steps"></div></div></section>`);
      this.put(block);
      this.agents[e.agent_id] = { el: block, steps: $(".steps", block), body: $(".agent-body", block), status: $(".status", block), role: d.role, count: 0, at: Date.parse(e.at) || Date.now() };
      if (live) this.sv.setLive({ state: "thinking", text: t("{role} берётся за работу", { role: roleName(d.role) }) });
      return;
    }
    if (e.type === "tool") {
      if (HIDDEN_TOOLS.has(d.tool)) return;
      const box = this.stepsFor(e.agent_id);
      const row = h(`<button type="button" class="step-row" data-s="run" aria-expanded="false" data-testid="step">${stIcon("run")}<span class="tool">${esc(d.tool)}</span><span class="tgt">${esc(d.arg || "")}</span><span class="meta">${esc(t("выполняется…"))}</span></button>`);
      box.appendChild(row);
      this.steps[`${e.agent_id}|${d.id}`] = row;
      if (a) a.count += 1;
      if (live) this.sv.setLive({ state: "typing", text: `${roleName(this.roleOf(e.agent_id))}: ${d.tool} ${d.arg || ""}`.trim() });
      return;
    }
    if (e.type === "tool_done") {
      const row = this.steps[`${e.agent_id}|${d.id}`];
      if (!row) return;
      const s = d.ok ? "ok" : "err";
      row.dataset.s = s;
      row.querySelector(".st").outerHTML = stIcon(s);
      const meta = row.querySelector(".meta");
      if (d.added || d.deleted) meta.innerHTML = `<span class="add">+${d.added || 0}</span>${d.deleted ? ` <span class="del">−${d.deleted}</span>` : ""}`;
      else if (!d.ok && d.note) meta.textContent = d.note.split("\n")[0].slice(0, 60);
      else if (d.lines) meta.textContent = tn(d.lines, "строка", "строки", "строк");
      else meta.textContent = d.ok ? "" : t("ошибка");
      const body = d.diff ? diffLinesHTML(d.diff, d.more) : d.output ? `<div class="code"><div class="out">${esc(d.output)}</div></div>` : (!d.ok && d.note ? `<div class="code"><div class="out err">${esc(d.note)}</div></div>` : "");
      if (body) {
        row.insertAdjacentHTML("beforeend", ic("chevron-right", "icon--xs chev"));
        const el = h(`<div class="step-body" hidden>${body}</div>`);
        row.after(el);
        row.addEventListener("click", () => { el.hidden = !el.hidden; row.setAttribute("aria-expanded", String(!el.hidden)); this.sv.unstick(); });
      }
      if (!d.ok && live) this.sv.setLive({ state: "error", text: `${roleName(this.roleOf(e.agent_id))}: ${row.querySelector(".tool").textContent} — ${t("ошибка")}`, keep: true });
      return;
    }
    if (e.type === "text") {
      if (a) { a.body.appendChild(h(`<div class="msg-text">${markdown(d.text)}</div>`)); a.lastText = (d.text || "").trim(); }
      else { this.lastLeadText = this.put(h(`<div class="msg-text">${markdown(d.text)}</div>`)); this.lastLeadRaw = d.text || ""; }
      return;
    }
    if (e.type === "todos" && e.agent_id === "lead") {
      const todos = d.todos || [];
      const done = todos.filter((x) => x.status === "completed").length;
      const card = h(`<section class="plan" data-testid="plan" aria-label="${esc(t("План"))}"><div class="plan-head">${ic("list-checks")}${esc(t("План"))}<span class="muted">${esc(t("{a} из {b}", { a: done, b: todos.length }))}</span></div><ol>${todos.map((x) => {
        const s = x.status === "completed" ? "done" : x.status === "in_progress" ? "run" : "todo";
        return `<li data-s="${s}">${s === "done" ? ic("circle-check") : s === "run" ? ic("loader-circle", "spin") : ic("circle")}<span>${esc(x.content)}</span></li>`;
      }).join("")}</ol></section>`);
      if (this.plan) this.plan.replaceWith(card); else this.put(card);
      this.plan = card;
      return;
    }
    if (e.type === "agent_done") {
      if (!a) return;
      const ok = d.status === "done";
      const secs = ((Date.parse(e.at) || Date.now()) - a.at) / 1000;
      a.status.dataset.s = ok ? "ok" : "err";
      a.status.innerHTML = ok ? `${ic("check", "icon--sm")}${esc(t("готово"))} · ${esc(tn(a.count, "шаг", "шага", "шагов"))} · ${mmss(secs)}`
        : `${ic("x", "icon--sm")}${esc(d.status === "stopped" ? t("остановлен") : t("ошибка"))}`;
      if (d.summary && ok && d.summary.trim() !== a.lastText) a.body.appendChild(h(`<div class="msg-text agent-sum">${markdown(d.summary.split("\n").slice(0, 6).join("\n"))}</div>`));
      if (!ok && d.error) a.body.appendChild(h(`<div class="notice err">${ic("circle-x")}<span>${esc(d.error)}</span></div>`));
      if (ok) { a.el.dataset.open = "false"; a.el.querySelector(".agent-head").setAttribute("aria-expanded", "false"); }
      return;
    }
    if (e.type === "repo") {
      const text = { cloning: t("Клонирую {repo}…", { repo: d.repo }), ready: t("Работаю в {repo}, ветка {branch} (от {base})", { repo: d.repo, branch: d.branch, base: d.base }),
        committed: t("Коммит {sha} в рабочую ветку · файлов: {n}", { sha: d.sha, n: d.files }) }[d.status];
      if (text) this.note(text, d.status === "committed" ? "git-branch" : "book");
      return;
    }
    if (e.type === "attachment") { this.put(attachmentCard(this.sv.chatId, d)); return; }
    if (e.type === "super_plan") { this.planCard = this.put(planCard(d.plan || {}, this)); this.paintApprove(); return; }
    if (e.type === "super_team") { this.board = new Board(this, d); return; }
    if (e.type === "super_part" || e.type === "super_judge" || e.type === "super_phase") {
      if (!this.board) this.board = new Board(this, {});
      if (e.type === "super_phase" && d.phase === "continue") {
        this.note(d.done?.length ? t("Продолжаю остановленную работу: готовые части ({p}) не пересобираются, доделываю {q}", { p: d.done.join(", "), q: (d.redo || []).join(", ") || t("проверку") })
          : t("Продолжаю остановленную работу с места остановки"), "refresh-cw");
      }
      const text = this.board.apply(e.type, d);
      if (live && text) this.sv.setLive({ state: "typing", text: `Super agent: ${text}` });
      return;
    }
    if (e.type === "super_report") { this.put(reportCard(d)); return; }
    if (e.type === "preview") { this.put(previewCard(this.sv.chatId, d)); return; }
    if (e.type === "key_rotation") { this.note(t("Ключ ••••{a} упёрся в лимит — запросы перешли на ••••{b}", { a: d.from_tail, b: d.to_tail }), "key-round"); return; }
    if (e.type === "model_switch") { this.note(t("Модель {a} недоступна ({why}) — работаю на {b}", { a: d.from, why: d.reason, b: d.to }), "refresh-cw"); return; }
    if (e.type === "super_retry") { this.note(t("Шаг «{s}» прервал сбой API модели — повторю через {n} с", { s: d.description || d.agent, n: d.in }), "refresh-cw"); return; }
    if (e.type === "resumed") { this.note(t("Сервер перезапускался — продолжаю с места остановки"), "refresh-cw"); return; }
    if (e.type === "keys_waiting") {
      const msg = d.why === "busy" ? "Все ключи {p} заняты другими запросами — жду свободный"
        : d.why === "limited" ? "Все ключи {p} в лимите — жду, пока какой-нибудь освободится"
        : "Все ключи {p} заняты или в лимите — жду свободный";
      this.note(t(msg, { p: d.provider }), "clock"); return;
    }
    if (e.type === "auto_models") {
      this.note(d.status === "started" ? t("Роли ещё не настроены — подбираю самые сильные доступные модели…")
        : `${t("Модели")}: ${(d.assignments || []).map((x) => `${roleName(x.role)} — ${x.model}`).join(", ")}`, "users");
    }
  }

  // the plan's «Утвердить»: on the chat's last «Super agent» turn, when it is a finished plan and nothing runs
  setApprove(state) { this.approveState = state; this.paintApprove(); }

  paintApprove() {
    const box = this.planCard && $(".sp-acts", this.planCard);
    if (!box) return;
    const st = this.approveState || "old";
    box.innerHTML = st === "approve" ? `<button type="button" class="btn btn--primary" data-approve data-testid="approve-plan">${ic("play")}${esc(t("Утвердить и запустить"))}</button><span class="muted">${esc(t("Правки — напишите сообщением, ведущий переделает план"))}</span>`
      : st === "approved" ? `<span class="sp-ok">${ic("circle-check")}${esc(t("План утверждён — команда работает ниже"))}</span>` : "";
    box.hidden = !box.innerHTML;
    const b = $("[data-approve]", box);
    if (b) b.addEventListener("click", async () => {
      b.disabled = true;
      try { await api.approvePlan(this.sv.chatId, this.id); await this.sv.afterSend(); } catch (err) { b.disabled = false; toast(errorText(err), { error: true }); }
    });
  }

  // «Продолжить»: on the team turn that stopped (failed, stopped, parts left), while nothing runs
  setContinue(on) {
    if (!on) { this.contEl?.remove(); this.contEl = null; return; }
    if (!this.contEl) {
      this.contEl = h(`<div class="sp-acts sp-continue" data-testid="super-continue"><button type="button" class="btn btn--primary" data-continue>${ic("play")}${esc(t("Продолжить с места остановки"))}</button><span class="muted">${esc(t("Готовые части сохранятся, команда доделает остальное. Можно и написать «продолжай»"))}</span></div>`);
      const b = $("[data-continue]", this.contEl);
      b.addEventListener("click", async () => {
        b.disabled = true;
        try { await api.continueSuper(this.sv.chatId); await this.sv.afterSend(); } catch (err) { b.disabled = false; toast(errorText(err), { error: true }); }
      });
    }
    this.el.appendChild(this.contEl); // the last thing of the turn
  }

  async finish(data) {
    if (this.done) return;
    this.done = true;
    // the turn is over: nothing in its plan is «in progress» any more
    this.plan?.querySelectorAll('li[data-s="run"]').forEach((li) => { li.dataset.s = "todo"; li.querySelector("svg").outerHTML = ic("circle"); });
    if (data.result) {
      const full = markdown(data.result);
      if (this.lastLeadText) this.lastLeadText.innerHTML = full;
      else this.lastLeadText = this.put(h(`<div class="msg-text">${full}</div>`));
      this.lastLeadRaw = data.result;
    }
    // a copy button under the final answer, as in Claude Desktop
    if (this.lastLeadText && this.lastLeadRaw?.trim()) this.lastLeadText.after(h(`<div class="msg-acts msg-acts--lead" data-copy-src="lead">${copyBtn()}</div>`));
    if (data.error) this.note(t("Ход прерван: {e}", { e: data.error }), "circle-x", "err");
    else if (data.status === "stopped") this.note(t("Ход остановлен"), "square");
    try {
      const ch = await api.chatChanges(this.sv.chatId, this.id);
      if (ch.files.length) this.put(changesCard(ch, this.id, this.sv));
    } catch { /* nothing to show */ }
  }
}

function changesCard(ch, runId, sv) {
  const card = h(`<section class="card" data-testid="changes-card" aria-label="${esc(t("Изменённые файлы"))}"><div class="card-head">${ic("file-diff")}<span class="ttl">${esc(tn(ch.files.length, "Изменён {n} файл", "Изменено {n} файла", "Изменено {n} файлов"))}</span>${delta(ch.added, ch.deleted)}<div class="acts"><button type="button" class="btn btn--sm" data-open>${esc(t("Открыть изменения"))}</button></div></div>${ch.files.slice(0, 12).map((f) => `<button type="button" class="file-row" data-file="${esc(f.path)}">${ic("file-code")}<span class="p">${splitPath(f.path)}</span>${f.binary ? `<span class="delta muted">${esc(t("файл"))}</span>` : delta(f.added, f.deleted)}</button>`).join("")}${ch.files.length > 12 ? `<div class="file-more muted">${esc(t("и ещё {n}", { n: ch.files.length - 12 }))}</div>` : ""}</section>`);
  card.addEventListener("click", (e) => {
    const f = e.target.closest("[data-file]");
    if (f) sv.openChanges(runId, f.dataset.file);
    if (e.target.closest("[data-open]")) sv.openChanges(runId);
  });
  return card;
}

// ------------------------------------------------------------------ «Super agent»

const PART_STATUS = {
  building: (d) => (d.candidate > 1 ? t("строит вариант {n}", { n: d.candidate }) : t("строит")),
  review: (d) => (d.round ? t("ревью · раунд {n}", { n: d.round + 1 }) : t("ревью")),
  reviewed: (d) => (d.verdict === "pass" ? t("ревью пройдено") : d.verdict === "rework" ? t("на доработку") : t("ревью без вердикта")),
  rework: (d) => t("доработка {n}", { n: d.round || 1 }),
  judging: () => t("судья сравнивает варианты"),
  merging: (d) => t("слияние: конфликты в {n} файл.", { n: (d.conflicts || []).length }),
  merged: (d) => (d.carried ? t("готово раньше") : d.verdict === "pass" ? t("готово") : t("готово, есть замечания")),
  failed: (d) => t("не получилось: {e}", { e: d.error || "" }),
};
const PART_ICON = { merged: "circle-check", failed: "circle-x" };
const PHASE_TEXT = {
  wave: (d) => t("Волна {a} из {b}: части {p}", { a: d.wave, b: d.of, p: (d.parts || []).join(", ") }),
  fix: (d) => t("Исправления после финальной проверки · {n}", { n: d.round }),
  final_review: (d) => (d.round > 1 ? t("Финальная проверка · {n}", { n: d.round }) : t("Финальная проверка")),
  sync: () => t("Переношу результат в папку проекта"),
  finish: () => t("Ведущий запускает превью и пишет отчёт"),
  continue: (d) => t("Продолжаю с места остановки"),
};

function planCard(plan, turn) {
  const parts = plan.parts || [];
  const list = (items, icon = "circle") => `<ul class="sp-list">${items.map((c) => `<li>${ic(icon)}<span>${esc(c)}</span></li>`).join("")}</ul>`;
  const kind = { service: t("сервис — откроется по ссылке из чата"), static: t("страница — откроется в чате"), none: t("без превью") }[plan.preview?.kind] || "";
  const card = h(`<section class="card sp-plan" data-testid="super-plan" aria-label="${esc(t("План Super agent"))}">
    <div class="card-head">${ic("list-checks")}<span class="ttl">${esc(plan.title || t("План"))}</span><span class="muted">${esc(tn(parts.length, "{n} часть", "{n} части", "{n} частей"))}</span></div>
    <div class="sp-body">
      ${plan.goal ? `<p class="sp-goal">${esc(plan.goal)}</p>` : ""}
      ${plan.stack ? `<div class="sp-meta muted">${esc(plan.stack)}</div>` : ""}
      ${plan.questions?.length ? `<div class="sp-q"><div class="sp-h">${ic("circle-help")}${esc(t("Вопросы ведущего — ответьте сообщением"))}</div>${list(plan.questions, "circle-help")}</div>` : ""}
      <ol class="sp-parts">${parts.map((p) => `<li class="sp-part" data-testid="super-part">
        <div class="sp-ph"><span class="pid">${esc(p.id)}</span><b>${esc(p.title)}</b>${p.hard ? `<span class="tag" data-tip="${esc(t("Строят две модели, судья выбирает лучшее"))}">${esc(t("сложная · 2 варианта + судья"))}</span>` : ""}${p.depends_on?.length ? `<span class="muted">${esc(t("после {p}", { p: p.depends_on.join(", ") }))}</span>` : ""}</div>
        ${p.task ? `<div class="sp-task">${esc(p.task.length > 420 ? `${p.task.slice(0, 420)}…` : p.task)}</div>` : ""}
        <div class="sp-h">${esc(t("Критерии приёмки"))}</div>${list(p.criteria || [])}
        <div class="sp-skills">${ic("plug")}${p.skills?.length ? p.skills.map((x) => `<span class="sk">${esc(x)}</span>`).join("") : `<span class="muted">${esc(t("без скиллов"))}</span>`}</div>
      </li>`).join("")}</ol>
      ${plan.integration_criteria?.length ? `<div class="sp-h">${esc(t("Проверка целого"))}</div>${list(plan.integration_criteria)}` : ""}
      ${kind ? `<div class="sp-line">${ic("monitor-smartphone")}<span><b>${esc(t("Превью"))}:</b> ${esc(kind)}${plan.preview?.how ? ` · <span class="mono">${esc(plan.preview.how)}</span>` : ""}</span></div>` : ""}
      ${plan.new_skills?.length ? `<div class="sp-line">${ic("plug")}<span><b>${esc(t("Предлагаю скиллы"))}:</b> ${plan.new_skills.map((x) => `${esc(x.name)}${x.why ? ` — ${esc(x.why)}` : ""}`).join("; ")}. <span class="muted">${esc(t("Сам не устанавливаю: добавьте в «Плагинах», если нужно."))}</span></span></div>` : ""}
      ${plan.assumptions?.length ? `<details class="sp-more"><summary>${esc(t("Решения ведущего ({n})", { n: plan.assumptions.length }))}</summary>${list(plan.assumptions, "info")}</details>` : ""}
      ${plan.risks?.length ? `<details class="sp-more"><summary>${esc(t("Риски ({n})", { n: plan.risks.length }))}</summary>${list(plan.risks, "info")}</details>` : ""}
    </div>
    <div class="sp-acts" hidden></div>
  </section>`);
  return card;
}

class Board {
  constructor(turn, d) {
    this.turn = turn;
    this.rows = {};
    const team = [d.lead && `${t("ведущий и ревью")}: ${d.lead}`, d.builder && `${t("исполнители")}: ${d.builder}`,
      d.alt && `${t("второй вариант")}: ${d.alt}`].filter(Boolean).join(" · ");
    this.el = turn.put(h(`<section class="card sp-board" data-testid="super-board"><div class="card-head">${ic("users")}<span class="ttl">${esc(t("Super agent · команда"))}</span><span class="muted sp-phase"></span></div>
      ${team ? `<div class="sp-team muted">${esc(team)}${d.parallel ? ` · ${esc(t("параллельно до {n}", { n: d.parallel }))}` : ""}</div>` : ""}<div class="sp-rows"></div></section>`));
    for (const p of d.parts || []) this.row(p.id, p.title, p.hard);
  }

  row(id, title, hard) {
    if (this.rows[id]) return this.rows[id];
    const el = h(`<div class="sp-row" data-s="todo" data-testid="super-row"><div class="sp-rh"><span class="st">${ic("circle")}</span><span class="pid">${esc(id)}</span><span class="t">${esc(title || "")}${hard ? ` <span class="tag">${esc(t("2 варианта"))}</span>` : ""}</span><span class="what muted">${esc(t("ждёт"))}</span></div><div class="sp-notes"></div></div>`);
    $(".sp-rows", this.el).appendChild(el);
    this.rows[id] = el;
    return el;
  }

  apply(type, d) {
    if (type === "super_phase") {
      const text = (PHASE_TEXT[d.phase] || (() => ""))(d);
      $(".sp-phase", this.el).textContent = text;
      return text;
    }
    const row = this.row(d.part);
    const notes = $(".sp-notes", row);
    if (type === "super_judge") {
      notes.appendChild(h(`<div class="sp-note">${ic("badge-check")}<span>${esc(t("Судья выбрал вариант {n} ({m})", { n: d.winner, m: d.model || "" }))}${d.why ? `: ${esc(d.why)}` : ""}</span></div>`));
      return `${d.part}: ${t("судья выбрал вариант {n}", { n: d.winner })}`;
    }
    const text = (PART_STATUS[d.status] || (() => d.status))(d);
    row.dataset.s = d.status === "merged" ? "ok" : d.status === "failed" ? "err" : "run";
    $(".st", row).innerHTML = PART_ICON[d.status] ? ic(PART_ICON[d.status]) : ic("loader-circle", "spin");
    $(".what", row).textContent = text + (d.model && d.status === "building" ? ` · ${d.model}` : "");
    if ((d.status === "reviewed" && d.verdict === "pass") || d.status === "merged") {
      for (const u of notes.querySelectorAll(".sp-issues:not(.fixed)")) { u.classList.add("fixed"); u.title = t("исправлено на доработке"); }
    }
    if (d.status === "reviewed" && d.verdict !== "pass" && d.issues?.length) {
      notes.appendChild(h(`<ul class="sp-issues">${d.issues.slice(0, 4).map((x) => `<li><span class="sev" data-s="${esc(x.severity)}">${esc(x.severity)}</span>${x.where ? `<span class="mono">${esc(x.where)}</span> ` : ""}${esc(x.problem)}</li>`).join("")}</ul>`));
    }
    return `${d.part}: ${text}`;
  }
}

function reportCard(d) {
  const ok = d.verdict === "pass" && !(d.parts || []).some((p) => p.status !== "merged"); // a part left out is not «всё принято»
  const rows = d.criteria || [];
  const done = rows.filter((r) => r.ok).length;
  const card = h(`<section class="card sp-report" data-testid="super-report"><div class="card-head">${ic("badge-check")}<span class="ttl">${esc(t("Итог проверки"))}</span><span class="sp-verdict" data-v="${ok ? "pass" : "rework"}">${esc(ok ? t("всё принято") : t("есть замечания"))} · ${esc(t("{a} из {b}", { a: done, b: rows.length }))}</span></div>
    <ul class="sp-res">${rows.map((r) => `<li data-ok="${r.ok === true ? "1" : r.ok === false ? "0" : ""}">${ic(r.ok === true ? "circle-check" : r.ok === false ? "circle-x" : "circle")}<span>${esc(r.text)}${r.evidence ? `<span class="muted"> — ${esc(r.evidence)}</span>` : ""}</span></li>`).join("")}</ul>
    ${d.tests ? `<div class="sp-line">${ic("square-terminal")}<span class="mono">${esc(d.tests)}</span></div>` : ""}
    ${(d.parts || []).some((p) => p.status !== "merged") ? `<div class="sp-line err-text">${ic("circle-x")}<span>${esc(t("Не вошли: {p}", { p: d.parts.filter((p) => p.status !== "merged").map((p) => `${p.id} ${p.title}`).join(", ") }))}</span></div>` : ""}
    ${d.over_time ? `<div class="sp-line">${ic("clock")}<span>${esc(t("Время вышло (SUPER_MAX_HOURS): отчёт по тому, что успели"))}</span></div>` : ""}
  </section>`);
  return card;
}

function previewCard(chatId, d) {
  const card = h(`<section class="card sp-preview att" data-testid="preview"><div class="card-head">${ic("monitor-smartphone")}<span class="ttl">${esc(d.title || t("Сервис"))}</span><span class="muted">${esc(t("запущен на сервере"))}</span><div class="acts"><button type="button" class="btn btn--sm btn--primary" data-open>${ic("external-link")}${esc(t("Открыть"))}</button><button type="button" class="btn btn--sm" data-show>${ic("eye")}${esc(t("Показать здесь"))}</button></div></div>${d.command ? `<div class="att-cap mono">${esc(d.command)}</div>` : ""}<div class="att-view" hidden></div></section>`);
  const view = $(".att-view", card);
  card.addEventListener("click", async (e) => {
    if (e.target.closest("[data-open]")) {
      const w = window.open("", "_blank"); // before the request: a popup opened later is blocked
      try {
        const r = await api.appLink(chatId);
        if (w) { w.opener = null; w.location.href = r.url; } else window.location.assign(r.url);
      } catch (err) { w?.close(); toast(errorText(err), { error: true }); }
    }
    if (e.target.closest("[data-show]")) {
      if (!view.hidden) { view.hidden = true; view.innerHTML = ""; return; }
      view.hidden = false;
      view.innerHTML = `<div class="mempty">${esc(t("Запускаю…"))}</div>`;
      try { view.innerHTML = frame((await api.appLink(chatId)).url, "frame"); } catch (err) { view.innerHTML = `<div class="mempty">${esc(errorText(err))}</div>`; }
    }
  });
  return card;
}

// ------------------------------------------------------------------ files shown in the chat

function frame(url, cls) {
  // its own sandbox: no same-origin access, so a page can never touch the app or the session
  return `<iframe class="${cls}" src="${esc(url)}" sandbox="allow-scripts allow-forms allow-modals allow-popups" referrerpolicy="no-referrer" loading="lazy" title=""></iframe>`;
}

async function download(chatId, path) {
  try { saveBlob(await api.chatFileBlob(chatId, path), path.split("/").pop()); } catch (e) { toast(errorText(e), { error: true }); }
}

function attachmentCard(chatId, d) {
  const name = d.path.split("/").pop();
  const [kindName, icon] = KIND[d.kind] || KIND.file;
  const meta = `${t(kindName)} · ${sizeText(d.size || 0)}`;
  const dl = `<button type="button" class="btn btn--sm" data-dl>${ic("download")}${esc(t("Скачать"))}</button>`;
  let card;
  if (["html", "image", "pdf", "sheet", "text"].includes(d.kind)) {
    card = h(`<section class="card att att--${esc(d.kind)}" data-testid="attachment"><div class="card-head">${ic(icon)}<span class="ttl">${esc(name)}</span><span class="muted">${esc(meta)}</span><div class="acts">${d.kind === "html" ? `<button type="button" class="btn btn--sm" data-full>${ic("external-link")}${esc(t("На весь экран"))}</button>` : ""}${dl}</div></div>${d.caption ? `<div class="att-cap">${esc(d.caption)}</div>` : ""}<div class="att-view"><div class="mempty">${esc(t("Загружаю…"))}</div></div></section>`);
  } else {
    card = h(`<section class="card att-doc" data-testid="attachment"><span class="ic">${ic(icon)}</span><div class="att-doc-t"><div class="nm">${esc(name)}</div><div class="mt">${esc(meta)}${d.caption ? ` · ${esc(d.caption)}` : ""}</div></div><div class="acts">${dl}</div></section>`);
  }
  card.addEventListener("click", (e) => { if (e.target.closest("[data-dl]")) download(chatId, d.path); });
  const viewBox = $(".att-view", card);
  if (viewBox) {
    (async () => {
      try {
        if (d.kind === "html") {
          const url = await api.chatLink(chatId, d.path);
          viewBox.innerHTML = frame(url, "frame");
          $("[data-full]", card).addEventListener("click", () => {
            const box = h(`<div class="att-full" role="dialog" aria-label="${esc(name)}"><div class="att-full-h">${ic("file-code")}<b>${esc(name)}</b><span class="sp"></span><a class="btn btn--sm" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${ic("external-link")}${esc(t("В новой вкладке"))}</a><button type="button" class="ib" data-x aria-label="${esc(t("Закрыть"))}">${ic("x")}</button></div>${frame(url, "att-full-frame")}</div>`);
            const close = () => { box.remove(); document.removeEventListener("keydown", onKey, true); };
            const onKey = (ev) => { if (ev.key === "Escape") { ev.stopPropagation(); close(); } };
            document.addEventListener("keydown", onKey, true);
            $("[data-x]", box).addEventListener("click", close);
            document.body.appendChild(box);
          });
        } else if (d.kind === "image") {
          const url = await api.chatLink(chatId, d.path);
          viewBox.innerHTML = `<img src="${esc(url)}" alt="${esc(name)}" loading="lazy">`;
        } else if (d.kind === "pdf") {
          viewBox.innerHTML = `<iframe class="frame" src="${esc(await api.chatLink(chatId, d.path))}" title="${esc(name)}"></iframe>`;
        } else if (d.kind === "sheet") {
          const data = await api.chatPreview(chatId, d.path);
          const sheet = data.sheets[0];
          viewBox.innerHTML = sheet ? `${data.sheets.length > 1 ? `<div class="att-cap">${esc(t("Лист «{s}» (из {n})", { s: sheet.name, n: data.sheets.length }))}</div>` : ""}<div class="tblwrap"><table class="tbl">${sheet.rows.map((r, i) => `<tr>${r.map((c) => (i ? `<td>${esc(c)}</td>` : `<th>${esc(c)}</th>`)).join("")}</tr>`).join("")}</table></div>` : "";
        } else if (d.kind === "text") {
          const text = await (await api.chatFileBlob(chatId, d.path)).text();
          viewBox.innerHTML = `<div class="code"><div class="out">${esc(text.slice(0, 8000))}</div></div>`;
        }
      } catch { viewBox.innerHTML = `<div class="mempty">${esc(t("Просмотр недоступен — файл можно скачать."))}</div>`; }
    })();
  }
  return card;
}

// ------------------------------------------------------------------ the session

export async function renderChat(view, ctx, chatId) {
  view.innerHTML = `<div class="chat"><div class="chat-col"><div class="chat-scroll" id="chat-scroll"><div class="transcript" id="transcript" data-testid="thread"></div><div class="transcript live-slot" id="live"></div></div></div></div>`;
  const scroll = $("#chat-scroll", view);
  const thread = $("#transcript", view);
  const liveSlot = $("#live", view);
  const col = $(".chat-col", view);
  const chatEl = $(".chat", view);
  let alive = true;
  let stick = true;
  let running = false;
  let lastEvent = 0;
  let chat = null;
  let headerChanges = null;
  let liveState = null;
  let liveTimer = 0;
  const turns = new Map();
  const timers = [];

  const sv = {
    chatId,
    unstick() { stick = false; },
    setLive(l) {
      if (!l) { liveState = null; paintLive(); return; }
      if (liveState?.keep && !l.final && Date.now() - liveState.since < 1500) return; // let an error show for a moment
      const sameText = liveState && liveState.text === l.text && liveState.state === l.state;
      liveState = { ...l, since: Date.now(), at: l.at || (sameText ? liveState.at : liveState?.at || Date.now()) };
      if (l.resetTime) liveState.at = Date.now();
      paintLive();
    },
    openChanges: (runId, path) => openChanges(runId, path),
    async afterSend() { stick = true; liveState = null; await refresh(true); toBottom(); },
  };

  function paintLive() {
    if (!liveState) { liveSlot.innerHTML = ""; return; }
    let w = $(".waiting", liveSlot);
    if (!w) {
      liveSlot.innerHTML = `<div class="waiting" aria-live="polite" data-testid="live"><span class="lt"></span><span class="tm"></span></div>`;
      w = $(".waiting", liveSlot);
      if (Mascot()) w.prepend(Mascot().create({ size: 20, state: liveState.state }));
    } else if (Mascot()) {
      const m = $(".mascot", w);
      if (m && !m.classList.contains(`mascot--${liveState.state}`)) Mascot().setState(m, liveState.state);
    }
    $(".lt", w).textContent = liveState.text;
    tick();
    if (stick) toBottom();
  }
  function tick() {
    const tm = $(".tm", liveSlot);
    if (!tm || !liveState) return;
    tm.textContent = liveState.final ? "" : `· ${mmss((Date.now() - (liveState.turnAt || liveState.at)) / 1000)}`;
  }
  liveTimer = setInterval(tick, 1000);

  scroll.addEventListener("scroll", () => { stick = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 120; });
  const toBottom = () => { scroll.scrollTop = scroll.scrollHeight; };

  thread.addEventListener("click", (e) => {
    const head = e.target.closest(".agent-head");
    if (head) {
      const block = head.closest(".agent");
      const open = block.dataset.open !== "true";
      block.dataset.open = String(open);
      head.setAttribute("aria-expanded", String(open));
      stick = false;
    }
  });

  let comp = null;
  const makeComposer = (info) => composer({
    chat: { repo: info.repo, branch: info.branch }, draftKey: `draft.${chatId}`, placeholder: t("Ответьте или добавьте задачу"),
    onSend: async (p) => {
      await api.sendChatMessage(chatId, { prompt: p.prompt, mode: p.mode, model: p.model, effort: p.effort }, p.files);
      stick = true;
      liveState = null;
      await refresh(true);
      toBottom();
    },
    onStop: async () => {
      try { await api.stopChat(chatId); toast(t("Останавливаю…")); } catch (err) { toast(errorText(err), { error: true }); }
    },
  });

  // ---- titlebar: changes, PR, more
  function paintTitle() {
    const acts = [];
    if (headerChanges?.files.length) acts.push(`<button type="button" class="tb-btn" data-tact="changes" data-testid="changes-btn" data-tip="${esc(t("Все изменения сессии"))}">${ic("file-diff", "icon--sm")}<span class="hide-narrow">${esc(t("Изменения"))}</span>${delta(headerChanges.added, headerChanges.deleted)}</button>`);
    if (chat?.pr_url) acts.push(`<a class="tb-btn" href="${esc(chat.pr_url)}" target="_blank" rel="noopener noreferrer" data-tip="${esc(t("Открыть пул-реквест"))}">${ic("git-pull-request", "icon--sm")}<span class="hide-narrow">PR</span></a>`);
    acts.push(`<button type="button" class="ib muted" data-tact="more" aria-haspopup="menu" aria-expanded="false" aria-label="${esc(t("Действия с сессией"))}" data-tip="${esc(t("Действия с сессией"))}" data-testid="chat-more">${ic("ellipsis")}</button>`);
    ctx.setTitle(chat?.title || "", acts.join(""), (e) => {
      const b = e.target.closest("[data-tact]");
      if (!b) return;
      if (b.dataset.tact === "changes") openChanges(null);
      if (b.dataset.tact === "more") moreMenu(b);
    });
  }

  function moreMenu(anchor) {
    if (anchor.getAttribute("aria-expanded") === "true") { closeAll(true); return; }
    openMenu(anchor, mi({ icon: "pencil", label: t("Переименовать"), cmd: "rename" })
      + (chat?.repo ? mi({ icon: "git-pull-request", label: chat.pr_url ? t("Обновить пул-реквест") : t("Создать пул-реквест"), cmd: "pr", disabled: running || !chat.ahead }) : "")
      + mi({ icon: "download", label: t("Скачать файлы (.zip)"), cmd: "zip" }) + sep
      + mi({ icon: "trash-2", html: `<span class="err-text">${esc(t("Удалить сессию"))}</span>`, label: "delete", cmd: "delete", testid: "chat-delete" }), {
      placement: "bottom", align: "end", width: 240, label: t("Действия с сессией"),
      onSelect: async (cmd) => {
        closeAll(false);
        if (cmd === "rename") {
          const title = await promptBox(t("Переименовать сессию"), t("Название"), chat.title);
          if (title) { try { await api.renameChat(chatId, title); chat.title = title; paintTitle(); ctx.refreshChats(); } catch (err) { toast(errorText(err), { error: true }); } }
        }
        if (cmd === "pr") openPr();
        if (cmd === "zip") { try { saveBlob(await api.chatArchive(chatId), `aidd-${chatId}.zip`); } catch (err) { toast(errorText(err), { error: true }); } }
        if (cmd === "delete") {
          if (!(await confirmBox(t("Удалить сессию?"), t("Переписка и файлы этой сессии будут удалены."), t("Удалить")))) return;
          try { await api.deleteChat(chatId); ctx.refreshChats(); ctx.go("#/new"); } catch (err) { toast(errorText(err), { error: true }); }
        }
      },
    });
  }

  async function openPr() {
    try {
      toast(t("Отправляю ветку на GitHub…"));
      const res = await api.openChatPr(chatId);
      toast(t("Пул-реквест готов"));
      const last = [...turns.values()].pop();
      if (last) last.put(h(`<div class="notice">${ic("git-pull-request")}<span>${esc(t("Пул-реквест"))}: <a href="${esc(res.pr_url)}" target="_blank" rel="noopener noreferrer">${esc(res.pr_url)}</a></span></div>`));
      window.open(res.pr_url, "_blank", "noopener");
      refresh(true);
    } catch (err) { toast(errorText(err), { error: true }); }
  }

  // ---- changes panel
  let panel = null;
  async function openChanges(runId, path) {
    panel?.remove();
    panel = h(`<aside class="changes" id="changes-panel" aria-label="${esc(t("Изменения"))}" data-testid="changes-panel"><div class="changes-head"><span class="ttl">${esc(runId ? t("Изменения хода") : t("Изменения"))}</span><span class="sum"></span><div class="acts"><button type="button" class="btn btn--sm hide-narrow" data-zip>${ic("download")}.zip</button>${chat?.repo ? `<button type="button" class="btn btn--sm btn--primary" data-pr ${running || !chat.ahead ? "disabled" : ""}>${ic("git-pull-request")}${esc(chat.pr_url ? t("Обновить PR") : t("Создать PR"))}</button>` : ""}<button type="button" class="ib muted" data-close aria-label="${esc(t("Закрыть"))}" data-tip="${esc(t("Закрыть · Esc"))}">${ic("x")}</button></div></div><div class="changes-files" role="listbox" aria-label="${esc(t("Файлы"))}"></div><div class="changes-diff"><div class="mempty">${esc(t("Загружаю…"))}</div></div></aside>`);
    chatEl.appendChild(panel);
    panel.addEventListener("click", async (e) => {
      if (e.target.closest("[data-close]")) closeChanges();
      if (e.target.closest("[data-pr]")) openPr();
      if (e.target.closest("[data-zip]")) { try { saveBlob(await api.chatArchive(chatId), `aidd-${chatId}.zip`); } catch (err) { toast(errorText(err), { error: true }); } }
      const f = e.target.closest("[data-file]");
      if (f) show(f.dataset.file);
    });
    const list = $(".changes-files", panel);
    const diff = $(".changes-diff", panel);
    let ch;
    try { ch = await api.chatChanges(chatId, runId); } catch (err) { diff.innerHTML = `<div class="mempty">${esc(errorText(err))}</div>`; return; }
    $(".sum", panel).innerHTML = `${delta(ch.added, ch.deleted)}<span class="muted"> · ${esc(tn(ch.files.length, "{n} файл", "{n} файла", "{n} файлов"))}${chat?.branch ? ` · <span class="mono">${esc(chat.branch)}</span>` : ""}</span>`;
    if (!ch.files.length) { diff.innerHTML = `<div class="mempty">${esc(t("Файлы не менялись."))}</div>`; return; }
    list.innerHTML = ch.files.map((f) => `<button type="button" class="file-row" role="option" data-file="${esc(f.path)}">${ic("file-code")}<span class="p">${splitPath(f.path)}</span>${f.binary ? `<span class="delta muted">${esc(t("файл"))}</span>` : delta(f.added, f.deleted)}</button>`).join("");
    async function show(p) {
      $$(".file-row", list).forEach((r) => { const on = r.dataset.file === p; r.setAttribute("aria-current", String(on)); r.setAttribute("aria-selected", String(on)); });
      diff.innerHTML = `<div class="fname">${ic("file-code", "icon--sm")}<span>${esc(p)}</span></div><div class="mempty">${esc(t("Загружаю…"))}</div>`;
      try {
        const text = await api.chatDiff(chatId, p, runId);
        diff.innerHTML = `<div class="fname">${ic("file-code", "icon--sm")}<span>${esc(p)}</span></div>${diffHTML(text, p)}`;
      } catch (err) { diff.lastElementChild.textContent = errorText(err); }
    }
    show(path && ch.files.some((f) => f.path === path) ? path : ch.files[0].path);
  }
  function closeChanges() { panel?.remove(); panel = null; }
  const onKey = (e) => { if (e.key === "Escape" && panel && !document.querySelector(".menu, .dlg-wrap, .att-full")) closeChanges(); };
  document.addEventListener("keydown", onKey);

  // ---- loading and live updates
  async function refresh(force) {
    if (!alive) return;
    const data = await api.getChat(chatId);
    if (!alive) return;
    const first = !chat;
    chat = data;
    for (const td of chat.turns) {
      if (!turns.has(td.id)) {
        const tv = new Turn(td, sv);
        turns.set(td.id, tv);
        thread.appendChild(tv.el);
      }
    }
    const lastTurn = chat.turns[chat.turns.length - 1];
    for (;;) {
      const events = await api.chatEvents(chatId, lastEvent);
      for (const e of events) {
        lastEvent = Math.max(lastEvent, e.id);
        const tv = turns.get(e.run_id);
        const live = Boolean(lastTurn && e.run_id === lastTurn.id && (lastTurn.live || lastTurn.status === "running" || lastTurn.status === "queued"));
        tv?.apply(e, live);
      }
      if (events.length < 1000) break;
    }
    for (const td of chat.turns) {
      if (!td.live && ["done", "failed", "stopped"].includes(td.status)) await turns.get(td.id).finish(td);
    }
    const was = running;
    running = chat.status === "running";
    chat.turns.forEach((td) => turns.get(td.id)?.setContinue(!running && chat.super_continue === td.id));
    chat.turns.forEach((td, i) => {
      // the next «Super agent» turn: turns in other modes after a plan leave it waiting for approval
      const next = chat.turns.slice(i + 1).find((x) => x.mode === "super");
      const plan = td.mode === "super" && (td.phase || "plan") === "plan";
      turns.get(td.id)?.setApprove(!plan ? "old" : next ? (next.mode === "super" && next.phase === "execute" ? "approved" : "old")
        : td.status === "done" && !running ? "approve" : "old");
    });
    comp?.setRunning(running);
    if (running && lastTurn) {
      const at = Date.parse(lastTurn.started_at || lastTurn.created_at) || Date.now();
      if (!liveState || liveState.final) sv.setLive({ state: "thinking", text: t("Оркестратор ждёт ответ модели…") });
      liveState.turnAt = at;
    } else if (lastTurn && (was || first || force)) {
      const secs = ((Date.parse(lastTurn.finished_at) || Date.now()) - (Date.parse(lastTurn.started_at || lastTurn.created_at) || Date.now())) / 1000;
      const failed = lastTurn.status === "failed";
      const stopped = lastTurn.status === "stopped";
      sv.setLive({ state: failed ? "error" : was ? "done" : "idle", final: true,
        text: failed ? t("Ход прерван") : stopped ? t("Ход остановлен") : t("Ход завершён · {t}", { t: mmss(secs) }) });
      if (was && !failed) setTimeout(() => { if (liveState?.final && Mascot()) { const m = $(".mascot", liveSlot); if (m) Mascot().setState(m, "idle"); } }, 1600);
    }
    if (running || force || was !== running || !headerChanges) headerChanges = await api.chatChanges(chatId).catch(() => headerChanges);
    paintTitle();
    if (was && !running) ctx.refreshChats();
    if (stick) toBottom();
  }

  try {
    comp = makeComposer(await api.getChat(chatId));
    col.appendChild(comp.el);
    await refresh(true);
  } catch (err) {
    thread.innerHTML = `<div class="empty-note">${esc(t("Сессия не найдена"))}: ${esc(errorText(err))}</div>`;
    ctx.setTitle(t("Сессия не найдена"));
    return () => { alive = false; clearInterval(liveTimer); document.removeEventListener("keydown", onKey); };
  }
  toBottom();
  comp.focus();
  const loop = async () => {
    if (!alive) return;
    try { await refresh(false); } catch { /* the next tick tries again */ }
    if (alive) timers.push(setTimeout(loop, running ? 1000 : 6000));
  };
  timers.push(setTimeout(loop, running ? 1000 : 6000));
  return () => {
    alive = false;
    timers.forEach(clearTimeout);
    clearInterval(liveTimer);
    document.removeEventListener("keydown", onKey);
  };
}
