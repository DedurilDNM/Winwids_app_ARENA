// E2E: the main client (/app/, the desktop design with the phone layout) against a fake
// OpenAI-compatible aggregator (fake_llm.py on :9200) and a fake GitHub.
// Settings: a key into the pool, models picked automatically, a role's model by search.
// A session: the department works (plan, steps, sub-agents), the changes card and panel,
// a follow-up, files both ways, a session on a repository with a branch and a pull request.
// Then search, artifacts, plugins, the language switch and the phone.
//
//   python3 web/tests/fake_llm.py 9200 &   FRESH=1 web/tests/e2e-server.sh
//   NODE_PATH=$(npm root -g) ADMIN_PASSWORD=adminpass123 node web/tests/e2e-ui.mjs
import { createRequire } from "node:module";
import assert from "node:assert/strict";
import fs from "node:fs";
const { chromium, devices } = createRequire(import.meta.url)("playwright");

const BASE = process.env.BASE || "http://127.0.0.1:8000";
const LLM = process.env.LLM || "http://127.0.0.1:9200/v1";
const SHOTS = process.env.SHOTS || "";
const shot = async (p, name) => { if (SHOTS) await p.screenshot({ path: `${SHOTS}/${name}.png` }); };
const browser = await chromium.launch();
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: SHOTS ? 2 : 1 });
const page = await ctx.newPage();
const errors = [];
const watch = (p) => { p.on("pageerror", (e) => errors.push(e.message)); p.on("console", (m) => { if (m.type() === "error" && !/Failed to load resource/.test(m.text())) errors.push(m.text()); }); };
watch(page);

// login
await page.goto(`${BASE}/`);
assert.match(page.url(), /\/app\/$/);
await page.fill("[data-testid=login-email]", "admin@local");
await page.fill("[data-testid=login-password]", "wrong-password");
await page.click("[data-testid=login-submit]");
await page.waitForSelector(".login .err-text:has-text('Неверный email или пароль')");
await page.fill("[data-testid=login-password]", process.env.ADMIN_PASSWORD);
await page.click("[data-testid=login-submit]");
await page.waitForSelector("[data-testid=chat-input]");
assert.ok(await page.locator(".env-wrap .mascot").count() === 1, "the owl is on the empty screen");
assert.equal(await page.locator(".status-ring").count(), 0, "no status ring");
await shot(page, "ui-new");

// the user menu: Settings, Language, Sign out — nothing else
await page.click("[data-testid=user-btn]");
assert.deepEqual(await page.locator(".menu .mi .t").allInnerTexts(), ["Настройки", "Язык", "Выйти"]);
await shot(page, "ui-user-menu");
await page.keyboard.press("Escape");

// settings: a key, then the models automatically
await page.goto(`${BASE}/app/#/settings/keys`);
await page.click("[data-testid=key-add]");
await page.click("[data-testid=key-provider]");
await page.getByRole("menuitemradio", { name: /OpenAI-совместимый|Свой/ }).first().click();
await page.fill("[data-testid=key-secret]", "sk-good-2222");
await page.fill("[data-base]", LLM);
await page.click("[data-testid=key-submit]");
await page.waitForSelector("[data-testid=key]");
assert.match(await page.locator("[data-testid=key]").innerText(), /••••2222/);
await shot(page, "ui-keys");
await page.goto(`${BASE}/app/#/settings/roles`);
await page.click("[data-testid=auto-roles]");
await page.waitForSelector("[data-rank] table", { timeout: 60000 });

// a role's model: a searchable list of the aggregator's models; a name it does not list
await page.locator("[data-testid=role-model]").first().click();
await page.waitForSelector(".menu [data-testid=model-option]");
await page.fill(".menu [data-testid=menu-search]", "mini");
assert.equal(await page.locator(".menu [data-testid=model-option]").count(), 1);
await page.locator(".menu [data-testid=model-option]").click();
await page.waitForFunction(() => /fake-model-mini/.test(document.querySelector("[data-testid=role-model]").innerText));
await page.locator("[data-testid=role-model]").first().click();
await page.fill(".menu [data-testid=menu-search]", "my-own-model");
await page.locator(".menu [data-testid=model-typed]").first().click();
await page.waitForFunction(() => /my-own-model/.test(document.querySelector("[data-testid=role-model]").innerText));
await shot(page, "ui-roles");
// back to the strongest models for the run below
await page.click("[data-testid=auto-roles]");
await page.waitForSelector("[data-rank] table", { timeout: 60000 });
await page.locator("[data-rmenu]").first().click();
await page.getByRole("menuitem", { name: /Сбросить/ }).click();
await page.waitForSelector(".toast:has-text('Роль сброшена')");

// an unsent message stays in a new session after a visit to the settings
await page.click("[data-testid=new-chat]");
await page.fill("[data-testid=chat-input]", "черновик задачи");
await page.goto(`${BASE}/app/#/settings/engine`);
await page.waitForSelector("[data-testid=engine]");
await page.click("[data-testid=new-chat]");
assert.equal(await page.locator("[data-testid=chat-input]").inputValue(), "черновик задачи");

// the session's model: «Авто», «Мышление», «Другие модели» with search and a typed name
await page.click("[data-testid=model-btn]");
await page.click("[data-testid=effort-item]");
await page.locator("[data-testid=effort-option][data-arg=high]").click();
assert.match(await page.locator("[data-testid=model-btn]").innerText(), /Авто\s+high/);
await page.click("[data-testid=model-btn]");
await page.click("[data-testid=more-models]");
await page.waitForSelector(".menu [data-testid=model-option]");
await page.fill(".menu [data-testid=menu-search]", "mini");
await page.locator(".menu [data-testid=model-option]").click();
assert.match(await page.locator("[data-testid=model-btn]").innerText(), /fake-model-mini/);
await page.click("[data-testid=model-btn]");
await page.click("[data-testid=more-models]");
await page.fill(".menu [data-testid=menu-search]", "gpt-6.2-astra");
await page.locator(".menu [data-testid=model-typed]").first().click();
assert.match(await page.locator("[data-testid=model-btn]").innerText(), /gpt-6\.2-astra/);
await page.click("[data-testid=model-btn]");
await page.click("[data-testid=model-auto]");
await page.click("[data-testid=model-btn]");
await page.click("[data-testid=effort-item]");
await page.locator("[data-testid=effort-option][data-arg=auto]").click();
assert.equal((await page.locator("[data-testid=model-btn]").innerText()).trim(), "Авто");
await page.click("[data-testid=mode-btn]");
assert.equal(await page.locator(".menu [data-testid=mode-option]").count(), 3);
await page.keyboard.press("Escape");

// a new session
await page.fill("[data-testid=chat-input]", "Сделай hello.py и проверь запуск");
await page.keyboard.press("Enter");
await page.waitForURL(/#\/chat\/\d+/);
await page.waitForSelector("[data-testid=step]");
await page.waitForSelector("[data-testid=agent]");
await page.waitForSelector("[data-testid=live] .mascot");
await shot(page, "ui-running");
await page.waitForSelector("[data-testid=changes-card]", { timeout: 60000 });
await page.waitForSelector("[data-testid=live]:has-text('Ход завершён')");
assert.equal(await page.locator("[data-testid=turn]").count(), 1);
assert.equal(await page.locator("[data-testid=plan]").count(), 1, "the lead's plan is in the session");
assert.ok(await page.locator("[data-testid=agent]").count() >= 2, "sub-agents are shown");
assert.match(await page.locator("[data-testid=turn] > .msg-text").last().innerText(), /hello\.py/);
assert.match(await page.locator("[data-testid=chat-list]").innerText(), /Сделай hello\.py/);
assert.match(await page.locator("[data-testid=title]").innerText(), /Сделай hello\.py/);

// a sub-agent opens; a step opens with its diff; the changes panel
await page.locator("[data-testid=agent] .agent-head").first().click();
assert.equal(await page.locator("[data-testid=agent]").first().getAttribute("data-open"), "true");
const openable = page.locator("[data-testid=step]:has(.chev)").first();
await openable.click();
assert.equal(await openable.getAttribute("aria-expanded"), "true");
await page.click("[data-testid=changes-btn]");
await page.waitForSelector("[data-testid=changes-panel] .code .ln");
assert.match(await page.locator("[data-testid=changes-panel] .changes-diff").innerText(), /print\('Hello'\)/);
await shot(page, "ui-changes");
await page.keyboard.press("Escape");
assert.equal(await page.locator("[data-testid=changes-panel]").count(), 0);

// a follow-up in the same session
await page.fill("[data-testid=chat-input]", "Теперь тёмная тема: поменяй приветствие");
await page.keyboard.press("Enter");
await page.waitForFunction(() => document.querySelectorAll("[data-testid=turn]").length === 2);
await page.waitForFunction(() => document.querySelectorAll("[data-testid=changes-card]").length === 2, null, { timeout: 60000 });
assert.match(await page.locator("[data-testid=turn]").nth(1).locator("[data-testid=changes-card]").innerText(), /hello\.py[\s\S]*\+1[\s\S]*−1/);
await shot(page, "ui-done");

// files: an attachment goes with the message; the department sends back a live prototype and a table
fs.writeFileSync("/tmp/aidd-e2e-brief.csv", "задача,срок\nтаймер,1 день\n");
await page.setInputFiles("[data-testid=attach-input]", "/tmp/aidd-e2e-brief.csv");
assert.match(await page.locator(".att-chips").innerText(), /aidd-e2e-brief\.csv/);
await page.fill("[data-testid=chat-input]", "Сделай прототип экрана и таблицу итогов");
await page.keyboard.press("Enter");
await page.waitForFunction(() => document.querySelectorAll("[data-testid=attachment]").length === 3, null, { timeout: 90000 });
const frame = page.frameLocator(".att--html .frame").first();
await frame.locator("#go").click();
assert.equal(await frame.locator("#t").innerText(), "24:59"); // the prototype is live
await page.waitForSelector(".att--sheet .tbl");
assert.match(await page.locator(".att--sheet .tbl").innerText(), /Январь\s+42/);
const img = page.locator(".att--image img").first();
await img.waitFor();
await page.waitForFunction(() => { const i = document.querySelector(".att--image img"); return i && i.complete && i.naturalWidth === 1440; });
assert.equal(await page.evaluate(() => { try { return document.querySelector(".att--html .frame").contentWindow.document.title; } catch { return "blocked"; } }), "blocked");
assert.match(await page.locator("[data-testid=turn]").nth(2).innerText(), /uploads\/aidd-e2e-brief\.csv/);
await page.locator(".att--html").scrollIntoViewIfNeeded();
await shot(page, "ui-files");

// rename the session from the title bar
const chatUrl = page.url();
await page.click("[data-testid=chat-more]");
await page.getByRole("menuitem", { name: "Переименовать" }).click();
await page.fill(".dlg input", "Привет-скрипт");
await page.keyboard.press("Enter");
await page.waitForFunction(() => document.querySelector("[data-testid=title]").innerText === "Привет-скрипт");
await page.waitForFunction(() => /Привет-скрипт/.test(document.querySelector("[data-testid=chat-list]").innerText));

// a session on a GitHub repository: from a branch, a clone, commits, a pull request
await page.goto(`${BASE}/app/#/settings/github`);
await page.fill("[data-token]", "ghp_test_token_1234567890");
await page.getByRole("button", { name: "Подключить" }).click();
await page.waitForSelector("[data-testid=gh-status]", { timeout: 15000 });
await page.click("[data-testid=new-chat]");
await page.click("[data-testid=repo-btn]");
await page.locator(".menu [data-testid=repo-option]", { hasText: "octo/website" }).click();
assert.match(await page.locator("[data-testid=repo-btn]").innerText(), /website/);
await page.click("[data-testid=branch-btn]");
await page.getByRole("menuitemradio", { name: /main/ }).click();
assert.match(await page.locator("[data-testid=branch-btn]").innerText(), /main/);
await page.fill("[data-testid=chat-input]", "Сделай hello.py в репозитории");
await page.keyboard.press("Enter");
await page.waitForURL(/#\/chat\/\d+/);
await page.waitForSelector("[data-testid=live]:has-text('Ход завершён')", { timeout: 60000 });
assert.match(await page.locator("[data-testid=thread]").innerText(), /Работаю в octo\/website, ветка aidd\/chat-\d+ \(от main\)[\s\S]*Коммит [0-9a-f]+/);
assert.match(await page.locator(".chips").innerText(), /website[\s\S]*aidd\/chat-\d+/);
await page.click("[data-testid=changes-btn]");
await page.waitForSelector("[data-testid=changes-panel] [data-pr]:not([disabled])");
const popup = page.waitForEvent("popup").catch(() => null);
await page.click("[data-testid=changes-panel] [data-pr]");
await page.waitForSelector(".notice:has-text('Пул-реквест')", { timeout: 15000 });
await popup;
await page.waitForSelector(".tb-acts a[href*='pull']");
await shot(page, "ui-repo");
await page.evaluate(() => { try { localStorage.removeItem("aidd.ui.repo"); localStorage.removeItem("aidd.ui.branch"); } catch { /* */ } });

// search, artifacts, plugins
await page.click(".nav-item[data-route=search]");
await page.fill("[data-testid=search-input]", "привет");
await page.waitForSelector(".sr-row:has-text('Привет-скрипт')");
await page.keyboard.press("Enter");
await page.waitForURL(chatUrl);
await page.click(".nav-item[data-route=artifacts]");
await page.waitForSelector("[data-testid=artifacts] .art");
assert.equal(await page.locator("[data-testid=artifacts] .art").count(), 3);
await page.waitForSelector("[data-testid=artifacts] .art-prev iframe, [data-testid=artifacts] .art-prev img");
await shot(page, "ui-artifacts");
await page.click(".nav-item[data-route=plugins]");
await page.waitForSelector("[data-testid=skill]");
assert.ok(await page.locator("[data-testid=skill]").count() >= 3, "the built-in skills are listed");
await page.locator("[data-testid=skill] [data-open]").first().click();
await page.waitForSelector(".dlg .skill-body");
await page.keyboard.press("Escape");
await page.click("[data-tab=mcp]");
await page.waitForSelector(".plug:has-text('GitHub') .pill--ok");
await shot(page, "ui-plugins");

// the language: English everywhere, then back
await page.click("[data-testid=user-btn]");
await page.click("[data-testid=menu-lang]");
await page.getByRole("menuitemradio", { name: "English" }).click();
await page.waitForSelector("[data-testid=new-chat]:has-text('New session')");
await page.waitForSelector(".tab[data-tab=mcp]:has-text('Integrations')");
assert.match(await page.locator(".tabs").innerText(), /Skills[\s\S]*Integrations/);
await page.goto(chatUrl);
await page.waitForSelector("[data-testid=live]:has-text('Turn finished')");
assert.match(await page.locator("[data-testid=changes-card]").first().innerText(), /files? changed/);
await shot(page, "ui-english");
await page.goto(`${BASE}/app/#/settings/lang`);
await page.click("[data-lang=ru]");
await page.waitForSelector("[data-testid=new-chat]:has-text('Новая сессия')");

// the desktop app download (none built here) and the classic client still served
await page.goto(`${BASE}/app/#/settings/app`);
await page.waitForSelector("text=Сборки на сервере пока нет");
assert.equal((await page.request.get(`${BASE}/classic/`)).status(), 200);

// the phone
const phone = await (await browser.newContext({ ...devices["iPhone 13"] })).newPage();
watch(phone);
await phone.goto(`${BASE}/app/`);
await phone.fill("[data-testid=login-email]", "admin@local");
await phone.fill("[data-testid=login-password]", process.env.ADMIN_PASSWORD);
await phone.click("[data-testid=login-submit]");
await phone.waitForSelector("[data-testid=chat-input]");
const noSideScroll = async () => assert.ok(!(await phone.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)), "no sideways scroll");
await noSideScroll();
await shot(phone, "phone-new");
await phone.click("[data-testid=toggle-sidebar]");
await phone.waitForTimeout(400);
await shot(phone, "phone-drawer");
await phone.locator("[data-testid=chat-item]", { hasText: "Привет-скрипт" }).click();
await phone.waitForSelector("[data-testid=turn]");
await phone.waitForTimeout(500); // the drawer has slid away
assert.ok(!(await phone.evaluate(() => document.getElementById("app").classList.contains("drawer-open"))));
await noSideScroll();
await shot(phone, "phone-session");
await phone.click("[data-testid=changes-btn]");
await phone.waitForSelector("[data-testid=changes-panel] .code .ln");
await phone.waitForTimeout(400); // it slides in
const box = await phone.locator("[data-testid=changes-panel]").boundingBox();
assert.ok(box.width >= 389 && box.x === 0, "the changes panel takes the whole screen");
await shot(phone, "phone-changes");
await phone.click("[data-testid=changes-panel] [data-close]");
await phone.click("[data-testid=model-btn]");
await phone.waitForSelector(".menu");
const menu = await phone.locator(".menu").boundingBox();
assert.ok(menu.x >= 8 && menu.x + menu.width <= 390 - 8, "the menu fits the screen");
await shot(phone, "phone-model");
await phone.keyboard.press("Escape");
await phone.goto(`${BASE}/app/#/settings/keys`);
await phone.waitForSelector("[data-testid=key]");
await noSideScroll();
await shot(phone, "phone-settings");

assert.deepEqual(errors, []);
await browser.close();
console.log("e2e-ui: OK");
