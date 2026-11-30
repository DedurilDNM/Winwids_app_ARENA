// Pop-up menus (with sub-menus, search and keyboard control) and tooltips — the design's
// own behaviour: a menu opens over its anchor, arrows move between items, Esc closes.

import { $, $$, esc, h, ic, narrow } from "./ui.js";
import { t } from "./i18n.js";

// ---------------------------------------------------------------- tooltips

let tipEl = null;
let tipTimer = 0;
function showTip(el) {
  hideTip();
  if (matchMedia("(hover: none)").matches) return;
  tipTimer = setTimeout(() => {
    const text = el.dataset.tip;
    if (!text || !document.contains(el)) return;
    tipEl = h(`<div class="tip" role="tooltip">${esc(text)}</div>`);
    document.body.appendChild(tipEl);
    const r = el.getBoundingClientRect();
    const tr = tipEl.getBoundingClientRect();
    const below = r.top < 80;
    let left = Math.round(r.left + r.width / 2 - tr.width / 2);
    left = Math.max(6, Math.min(left, innerWidth - tr.width - 6));
    tipEl.style.left = `${left}px`;
    tipEl.style.top = `${below ? r.bottom + 6 : r.top - tr.height - 6}px`;
  }, 450);
}
function hideTip() { clearTimeout(tipTimer); if (tipEl) { tipEl.remove(); tipEl = null; } }
document.addEventListener("pointerover", (e) => { const el = e.target.closest?.("[data-tip]"); if (el) showTip(el); });
document.addEventListener("pointerout", (e) => { if (e.target.closest?.("[data-tip]")) hideTip(); });
document.addEventListener("focusin", (e) => { const el = e.target.closest?.("[data-tip]"); if (el && el.matches(":focus-visible")) showTip(el); });
document.addEventListener("focusout", hideTip);
document.addEventListener("pointerdown", hideTip);

// ---------------------------------------------------------------- menus

const stack = []; // open menus: {el, anchor, opts, level}
const layer = () => document.getElementById("layer");

function placeMenu(el, anchor, placement, align) {
  const r = anchor.getBoundingClientRect();
  el.style.visibility = "hidden";
  el.style.left = "0px";
  el.style.top = "0px";
  const mr = el.getBoundingClientRect();
  let top;
  let left;
  if (placement === "right" && narrow()) placement = "bottom";
  if (placement === "right") {
    left = r.right + 4; top = r.top - 5;
    if (left + mr.width > innerWidth - 8) left = r.left - mr.width - 4;
    if (top + mr.height > innerHeight - 8) top = innerHeight - 8 - mr.height;
  } else {
    left = align === "end" ? r.right - mr.width : r.left;
    if (align === "center") left = r.left + r.width / 2 - mr.width / 2;
    top = placement === "top" ? r.top - mr.height - 6 : r.bottom + 6;
    if (placement === "top" && top < 8) { top = r.bottom + 6; placement = "bottom"; }
    if (placement === "bottom" && top + mr.height > innerHeight - 8) { top = Math.max(8, r.top - mr.height - 6); placement = "top"; }
  }
  left = Math.max(8, Math.min(left, innerWidth - mr.width - 8));
  el.style.left = `${Math.round(left)}px`;
  el.style.top = `${Math.round(Math.max(8, top))}px`;
  el.dataset.placement = placement;
  el.style.visibility = "";
}

function items(el) { return $$(".mi", el).filter((i) => !i.hidden && i.getAttribute("aria-disabled") !== "true" && i.offsetParent !== null); }

/** Open a menu over `anchor`. opts: placement, align, width, label, role, focus ("search"),
 *  onSelect(cmd, arg, item, event) → true keeps it open, sub: {key: {html(), ...opts}},
 *  onOpen(el), onClose(), hotkeys {key: fn}. */
export function openMenu(anchor, html, opts = {}) {
  const level = opts.level || 0;
  closeFrom(level);
  const el = h(`<div class="menu" role="${opts.role || "menu"}" tabindex="-1" ${opts.label ? `aria-label="${esc(opts.label)}"` : ""}>${html}</div>`);
  if (opts.width) el.style.width = `${Math.min(opts.width, innerWidth - 16)}px`;
  layer().appendChild(el);
  placeMenu(el, anchor, opts.placement || "top", opts.align || "start");
  const entry = { el, anchor, opts, level };
  stack.push(entry);
  if (anchor?.hasAttribute("aria-expanded")) anchor.setAttribute("aria-expanded", "true");
  if (anchor?.classList.contains("mi")) anchor.classList.add("is-active");

  el.addEventListener("click", (e) => {
    const it = e.target.closest(".mi, [data-cmd]");
    if (!it || !el.contains(it) || it.getAttribute("aria-disabled") === "true") return;
    if (it.dataset.sub) { openSub(entry, it); return; }
    const cmd = it.dataset.cmd;
    if (!cmd) return;
    const keep = opts.onSelect && opts.onSelect(cmd, it.dataset.arg, it, e);
    if (keep !== true) closeAll(true);
  });
  // sub-menus open on a real move of the mouse only: when a list re-renders under a still
  // cursor the browser reports a «hover» too, and that must not switch the open sub-menu
  let hovered = null;
  el.addEventListener("mousemove", (e) => {
    if (matchMedia("(hover: none)").matches || (!e.movementX && !e.movementY)) return;
    const it = e.target.closest(".mi");
    if (!it || !el.contains(it) || it === hovered) return;
    hovered = it;
    // someone typing in the open sub-menu's search keeps it: no switching on hover then
    const open = stack[level + 1];
    if (open && open.el.contains(document.activeElement) && document.activeElement.matches("input, textarea")) return;
    // the timer acts only if the cursor is still over that item when it fires
    if (it.dataset.sub) { clearTimeout(entry.subT); entry.subT = setTimeout(() => { if (it.matches(":hover")) openSub(entry, it, true); }, 160); }
    else if (stack.length > level + 1) { clearTimeout(entry.subT); entry.subT = setTimeout(() => { if (it.matches(":hover")) closeFrom(level + 1); }, 200); }
  });
  const search = $(".msearch input", el);
  if (search && !opts.customSearch) search.addEventListener("input", () => filterMenu(el, search.value));
  if (opts.onOpen) opts.onOpen(el, entry);
  requestAnimationFrame(() => {
    if (opts.focus === "search" && search && !matchMedia("(hover: none)").matches) search.focus();
    else if (opts.focusEl) opts.focusEl(el);
    else (items(el)[0] || el).focus({ preventScroll: true });
  });
  return el;
}

/** Re-place an open menu after its content changed (e.g. a list loaded). */
export function replace(el) {
  const entry = stack.find((m) => m.el === el);
  if (entry) placeMenu(el, entry.anchor, entry.el.dataset.placement === "top" ? "top" : entry.opts.placement || "top", entry.opts.align || "start");
}

function openSub(entry, it, viaHover) {
  const key = it.dataset.sub;
  const sub = entry.opts.sub && entry.opts.sub[key];
  if (!sub) return null;
  const already = stack[entry.level + 1];
  if (already && already.anchor === it) return null;
  const m = openMenu(it, sub.html(), { ...sub, placement: "right", level: entry.level + 1, focus: sub.focus });
  if (viaHover) setTimeout(() => it.focus(), 0);
  return m;
}

export function filterMenu(el, q) {
  q = q.trim().toLowerCase();
  let any = false;
  $$(".mi[data-text]", el).forEach((i) => { const hit = !q || i.dataset.text.toLowerCase().includes(q); i.hidden = !hit; if (hit) any = true; });
  $$("[data-grouphead]", el).forEach((g) => { const id = g.dataset.grouphead; g.hidden = !$$(`.mi[data-group="${id}"]`, el).some((i) => !i.hidden); });
  const empty = $(".mempty", el);
  if (empty) empty.hidden = any;
}

export function closeFrom(level, restore) {
  while (stack.length > level) {
    const m = stack.pop();
    m.el.remove();
    if (m.anchor?.hasAttribute("aria-expanded")) m.anchor.setAttribute("aria-expanded", "false");
    if (m.anchor?.classList.contains("mi")) m.anchor.classList.remove("is-active");
    if (m.opts.onClose) m.opts.onClose();
    if (restore && stack.length === level && m.anchor) {
      const target = document.contains(m.anchor) ? m.anchor : (m.anchor.dataset.chip ? $(`[data-chip="${m.anchor.dataset.chip}"]`) : null);
      if (target && !matchMedia("(hover: none)").matches) target.focus();
    }
  }
}
export function closeAll(restore) { closeFrom(0, restore); }
export const menuOpen = () => stack.length > 0;

document.addEventListener("pointerdown", (e) => {
  if (!stack.length) return;
  if (stack.some((m) => m.el.contains(e.target))) return;
  if (stack.some((m) => m.anchor && m.anchor.contains(e.target))) return;
  closeAll(false);
}, true);
addEventListener("resize", () => closeAll(false));

document.addEventListener("keydown", (e) => {
  if (!stack.length) return;
  const top = stack[stack.length - 1];
  const inSearch = e.target.matches && e.target.matches(".msearch input, .menu input, .menu textarea, .menu select");
  if (e.key === "Escape") { e.preventDefault(); e.stopImmediatePropagation(); closeFrom(stack.length - 1, true); return; }
  if (e.key === "Tab" && !top.el.querySelector("form")) { closeAll(false); return; }
  if (top.el.querySelector("form") && e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
  const list = items(top.el);
  const i = list.indexOf(document.activeElement);
  if (e.key === "ArrowDown") { e.preventDefault(); (list[i + 1] || list[0])?.focus(); }
  else if (e.key === "ArrowUp") { e.preventDefault(); if (inSearch) return; (list[i - 1] || list[list.length - 1])?.focus(); }
  else if (e.key === "Home" && !inSearch) { e.preventDefault(); list[0]?.focus(); }
  else if (e.key === "End" && !inSearch) { e.preventDefault(); list[list.length - 1]?.focus(); }
  else if (e.key === "ArrowRight" && !inSearch && document.activeElement?.dataset.sub) { e.preventDefault(); openSub(top, document.activeElement); }
  else if (e.key === "ArrowLeft" && !inSearch && stack.length > 1) { e.preventDefault(); closeFrom(stack.length - 1, true); }
  else if (e.key === "Enter" && e.target.matches(".msearch input")) { e.preventDefault(); list[0]?.click(); }
  else if (top.opts.hotkeys && !inSearch && top.opts.hotkeys[e.key]) { e.preventDefault(); top.opts.hotkeys[e.key](); }
});

// ---------------------------------------------------------------- item markup

/** One menu item. o: label|html, icon, cmd, arg, radio, checked, disabled, sub, text (search),
 *  group, note, r (right-side html), kbd, x (a small × command), testid. */
export const mi = (o) => {
  const role = o.radio ? "menuitemradio" : "menuitem";
  const checked = o.radio ? ` aria-checked="${!!o.checked}"` : "";
  const dis = o.disabled ? ` aria-disabled="true"` : "";
  const data = `${o.cmd ? ` data-cmd="${esc(o.cmd)}"` : ""}${o.arg != null ? ` data-arg="${esc(o.arg)}"` : ""}${o.sub ? ` data-sub="${esc(o.sub)}" aria-haspopup="menu"` : ""}${o.text ? ` data-text="${esc(o.text)}"` : ""}${o.group ? ` data-group="${esc(o.group)}"` : ""}${o.testid ? ` data-testid="${esc(o.testid)}"` : ""}`;
  const right = [o.note ? `<span class="note">${ic("info")}${esc(o.note)}</span>` : "", o.r ? `<span>${o.r}</span>` : "",
    o.x ? `<span class="x" data-cmd="${esc(o.x)}" aria-label="${esc(t("Убрать"))}">${ic("x", "icon--sm")}</span>` : "",
    o.radio ? ic("check", "check") : "", o.kbd ? `<span class="kbd">${esc(o.kbd)}</span>` : "", o.sub ? ic("chevron-right", "icon--sm") : ""].join("");
  return `<button type="button" class="mi" role="${role}"${checked}${dis}${data} tabindex="-1">${o.icon ? ic(o.icon) : ""}<span class="t">${o.html || esc(o.label)}</span>${right ? `<span class="r">${right}</span>` : ""}</button>`;
};
export const sep = `<div class="msep" role="separator"></div>`;
export const mhead = (text) => `<div class="mh">${esc(text)}</div>`;
export const msearch = (placeholder, extra = "") => `<div class="msearch">${ic("search", "icon--sm")}<input type="text" placeholder="${esc(placeholder)}" aria-label="${esc(placeholder)}" autocomplete="off" data-testid="menu-search">${extra}</div>`;
