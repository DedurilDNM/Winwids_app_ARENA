// Small helpers shared by every screen. Markup is built from strings, and every value that
// comes from the server or the user goes through esc() — markdown() included — so nothing
// a model writes can become live HTML.

import { t } from "./i18n.js";

export const $ = (s, r = document) => r.querySelector(s);
export const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
export const ic = (n, cls = "") => `<svg class="icon ${cls}" aria-hidden="true"><use href="#i-${n}"/></svg>`;
export const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
export const h = (html) => { const tpl = document.createElement("template"); tpl.innerHTML = html.trim(); return tpl.content.firstElementChild; };
export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
export const mmss = (sec) => {
  sec = Math.max(0, Math.floor(sec));
  if (sec >= 3600) return `${Math.floor(sec / 3600)}:${String(Math.floor((sec % 3600) / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`;
  return `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`;
};
export const narrow = () => matchMedia("(max-width: 760px)").matches;

export const pref = {
  get(k, d = null) { try { const v = localStorage.getItem(`aidd.ui.${k}`); return v === null ? d : v; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(`aidd.ui.${k}`, v); } catch { /* private mode */ } },
  del(k) { try { localStorage.removeItem(`aidd.ui.${k}`); } catch { /* private mode */ } },
  json(k, d) { try { return JSON.parse(this.get(k, "null")) ?? d; } catch { return d; } },
  setJson(k, v) { this.set(k, JSON.stringify(v)); },
};

/** «5 мин назад», «вчера», «12 нояб.» */
export function ago(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const s = (Date.now() - d.getTime()) / 1000;
  if (s < 60) return t("сейчас");
  if (s < 3600) return t("{n} мин назад", { n: Math.floor(s / 60) });
  if (s < 86400) return t("{n} ч назад", { n: Math.floor(s / 3600) });
  if (s < 2 * 86400) return t("вчера");
  return d.toLocaleDateString(t("ru-RU"), { day: "numeric", month: "short" });
}

export function sizeText(n) {
  if (n > 1048576) return `${(n / 1048576).toFixed(1)} ${t("МБ")}`;
  return `${Math.max(1, Math.round((n || 0) / 1024))} ${t("КБ")}`;
}

export function errorText(err) {
  if (!err) return t("Ошибка");
  if (err.status === 0) return t("Нет связи с сервером");
  return err.detail || err.message || String(err);
}

// ------------------------------------------------------------------ clipboard

/** Puts text on the clipboard; falls back to execCommand where the Clipboard API is missing (plain http, old WebView). */
export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; }
  } catch { /* fall through */ }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.cssText = "position:fixed;top:0;left:0;opacity:0;pointer-events:none";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  return ok;
}

// ------------------------------------------------------------------ toasts and dialogs

export function toast(text, { error = false, ms = 3800 } = {}) {
  const box = document.getElementById("toasts");
  if (!box) return;
  const el = h(`<div class="toast${error ? " toast--err" : ""}">${error ? ic("circle-x") : ic("circle-check")}<span>${esc(text)}</span></div>`);
  box.appendChild(el);
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 300); }, ms);
}

/** A modal dialog. build(body, close) fills it; close(value) resolves the promise. */
export function dialog(title, build, { width = 440 } = {}) {
  return new Promise((resolve) => {
    const prev = document.activeElement;
    const wrap = h(`<div class="dlg-wrap" role="presentation"><div class="dlg" role="dialog" aria-modal="true" aria-label="${esc(title)}">
      <div class="dlg-head"><b>${esc(title)}</b><button type="button" class="ib muted" data-close aria-label="${esc(t("Закрыть"))}">${ic("x")}</button></div>
      <div class="dlg-body"></div></div></div>`);
    wrap.querySelector(".dlg").style.width = `min(${width}px, calc(100vw - 24px))`;
    const close = (v) => {
      wrap.remove();
      document.removeEventListener("keydown", onKey, true);
      if (prev && document.contains(prev)) prev.focus();
      resolve(v);
    };
    const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); close(undefined); } };
    document.addEventListener("keydown", onKey, true);
    wrap.addEventListener("pointerdown", (e) => { if (e.target === wrap) close(undefined); });
    wrap.querySelector("[data-close]").addEventListener("click", () => close(undefined));
    document.body.appendChild(wrap);
    build(wrap.querySelector(".dlg-body"), close);
    setTimeout(() => (wrap.querySelector("input, textarea, select, .btn--primary") || wrap.querySelector(".dlg")).focus?.(), 0);
  });
}

export function confirmBox(title, text, okLabel, { danger = true } = {}) {
  return dialog(title, (body, close) => {
    body.innerHTML = `<p class="muted dlg-text">${esc(text)}</p><div class="dlg-acts"><button type="button" class="btn" data-no>${esc(t("Отмена"))}</button><button type="button" class="btn ${danger ? "btn--danger" : "btn--primary"}" data-yes>${esc(okLabel)}</button></div>`;
    body.querySelector("[data-no]").onclick = () => close(false);
    body.querySelector("[data-yes]").onclick = () => close(true);
  }).then(Boolean);
}

export function promptBox(title, label, value = "", okLabel = t("Сохранить")) {
  return dialog(title, (body, close) => {
    body.innerHTML = `<form class="dlg-form"><label class="lbl">${esc(label)}<input class="input input--full" value="${esc(value)}" maxlength="200" required></label><div class="dlg-acts"><button type="button" class="btn" data-no>${esc(t("Отмена"))}</button><button type="submit" class="btn btn--primary">${esc(okLabel)}</button></div></form>`;
    const input = body.querySelector("input");
    body.querySelector("[data-no]").onclick = () => close(null);
    body.querySelector("form").onsubmit = (e) => { e.preventDefault(); const v = input.value.trim(); if (v) close(v); };
    setTimeout(() => { input.focus(); input.select(); }, 0);
  });
}

export function saveBlob(blob, name) {
  if (window.aiddAndroid?.saveFile) { // the Android app: a WebView cannot save blobs itself
    const r = new FileReader();
    r.onload = () => window.aiddAndroid.saveFile(name, String(r.result).split(",")[1] || "", blob.type || "");
    r.readAsDataURL(blob);
    return;
  }
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 4000);
}

// ------------------------------------------------------------------ markdown (safe)

function inline(text) {
  let out = "";
  const re = /(`[^`]+`)|(\*\*[^*]+\*\*)|(\*[^*\s][^*]*\*)|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s)<]+)/g;
  let last = 0;
  let m;
  while ((m = re.exec(text))) {
    if (m.index > last) out += esc(text.slice(last, m.index));
    if (m[1]) out += `<code>${esc(m[1].slice(1, -1))}</code>`;
    else if (m[2]) out += `<strong>${esc(m[2].slice(2, -2))}</strong>`;
    else if (m[3]) out += `<em>${esc(m[3].slice(1, -1))}</em>`;
    else out += `<a href="${esc(m[5] || m[6])}" target="_blank" rel="noopener noreferrer">${esc(m[4] || m[6])}</a>`;
    last = re.lastIndex;
  }
  if (last < text.length) out += esc(text.slice(last));
  return out;
}

const cells = (line) => line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());

/** Markdown → safe HTML: paragraphs, headings, lists, code fences, tables, inline code/bold/links. */
export function markdown(text) {
  const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
  let html = "";
  let list = null;
  let para = [];
  const flush = () => { if (para.length) html += `<p>${inline(para.join(" "))}</p>`; para = []; };
  const endList = () => { if (list) { html += `</${list}>`; list = null; } };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = line.match(/^\s*(`{3,}|~{3,})\s*([\w+-]*)/);
    if (fence) {
      flush(); endList();
      const body = [];
      for (i++; i < lines.length && !lines[i].trim().startsWith(fence[1]); i++) body.push(lines[i]);
      html += `<pre class="md-code"><code>${esc(body.join("\n"))}</code></pre>`;
      continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      flush(); endList();
      const head = cells(line);
      let rows = "";
      for (i += 2; i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i]); i++) rows += `<tr>${cells(lines[i]).map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`;
      i--;
      html += `<div class="tblwrap"><table class="tbl"><thead><tr>${head.map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>`;
      continue;
    }
    const heading = line.match(/^\s*(#{1,6})\s+(.*)$/);
    const item = line.match(/^\s*(?:[-*+]|(\d+)[.)])\s+(.*)$/);
    if (heading) {
      flush(); endList();
      const lvl = Math.min(6, heading[1].length + 2);
      html += `<h${lvl}>${inline(heading[2])}</h${lvl}>`;
    } else if (item) {
      flush();
      const tag = item[1] ? "ol" : "ul";
      if (list !== tag) { endList(); html += `<${tag}>`; list = tag; }
      html += `<li>${inline(item[2])}</li>`;
    } else if (/^\s*(-{3,}|\*{3,})\s*$/.test(line)) {
      flush(); endList();
      html += "<hr>";
    } else if (!line.trim()) {
      flush(); endList();
    } else {
      endList();
      para.push(line.trim());
    }
  }
  flush(); endList();
  return html;
}

// ------------------------------------------------------------------ unified diff → lines with numbers

export function diffHTML(text, label) {
  let oldN = 0;
  let newN = 0;
  const rows = [];
  const all = String(text || "").split("\n");
  while (all.length && all[all.length - 1] === "") all.pop(); // the newline at the end is not a line
  for (const l of all) {
    if (/^(diff --git|index |--- |\+\+\+ |new file mode|deleted file mode|similarity|rename |Binary files)/.test(l)) continue;
    if (l.startsWith("@@")) {
      const m = l.match(/-(\d+)(?:,\d+)? \+(\d+)/);
      if (m) { oldN = +m[1]; newN = +m[2]; }
      rows.push(`<div class="ln hunk"><span class="no"></span><span class="sg"></span>${esc(l)}</div>`);
      continue;
    }
    if (!l && !rows.length) continue;
    const k = l[0];
    const sg = k === "+" ? "+" : k === "-" ? "−" : " ";
    const cls = k === "+" ? "add" : k === "-" ? "del" : "";
    const no = k === "+" ? newN++ : k === "-" ? (oldN++, "") : (oldN++, newN++);
    rows.push(`<div class="ln ${cls}"><span class="no">${no}</span><span class="sg">${sg}</span>${esc(l.slice(1))}</div>`);
  }
  if (!rows.length) return `<div class="code"><div class="out dim">${esc(t("Нет текстовых изменений"))}</div></div>`;
  return `<div class="code" role="region" aria-label="${esc(label || "")}"><pre>${rows.join("")}</pre></div>`;
}

/** Diff lines as the server sends them in a tool step (["+a", "-b", " c"]). */
export function diffLinesHTML(lines, more) {
  const rows = (lines || []).map((l) => {
    const k = l[0];
    const cls = k === "+" ? "add" : k === "-" ? "del" : l.startsWith("@@") ? "hunk" : "";
    return `<div class="ln ${cls}"><span class="sg">${k === "+" ? "+" : k === "-" ? "−" : " "}</span>${esc(k === "+" || k === "-" || k === " " ? l.slice(1) : l)}</div>`;
  });
  if (more) rows.push(`<div class="ln hunk"><span class="sg"></span>${esc(t("… ещё {n} строк", { n: more }))}</div>`);
  return `<div class="code"><pre>${rows.join("")}</pre></div>`;
}
