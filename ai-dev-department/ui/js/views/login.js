// Sign in / sign up.

import { api } from "../api.js";
import { lang, setLang, t } from "../i18n.js";
import { $, errorText, esc } from "../ui.js";

export function renderLogin(root, { onLoggedIn, rerender }) {
  let mode = "login";
  root.innerHTML = `<div class="login"><div class="login-drag"></div><div class="login-card">
    <div class="login-top"><span class="login-mascot"></span><div><h1>AIDD</h1><p class="muted">${esc(t("Отдел ИИ-агентов: задачи, код, пул-реквесты"))}</p></div></div>
    <div class="tabs" role="tablist"><button type="button" class="tab" role="tab" data-mode="login">${esc(t("Вход"))}</button><button type="button" class="tab" role="tab" data-mode="register">${esc(t("Регистрация"))}</button><span class="sp"></span><button type="button" class="tab tab--lang" data-lang aria-label="${esc(t("Язык"))}">${lang() === "ru" ? "EN" : "RU"}</button></div>
    <form class="login-form" novalidate>
      <label class="lbl">Email<input class="input input--full" type="email" name="email" autocomplete="username" required placeholder="you@example.com" data-testid="login-email"></label>
      <label class="lbl">${esc(t("Пароль"))}<input class="input input--full" type="password" name="password" autocomplete="current-password" required data-testid="login-password"></label>
      <label class="lbl" data-invite hidden>${esc(t("Инвайт-код"))}<input class="input input--full" type="text" name="invite" autocomplete="off" placeholder="${esc(t("Код от администратора"))}"></label>
      <label class="check"><input type="checkbox" name="remember" checked><span>${esc(t("Запомнить меня на этом устройстве"))}</span></label>
      <div class="pop-err err-text" role="alert"></div>
      <button type="submit" class="btn btn--primary btn--full" data-testid="login-submit"></button>
    </form></div></div>`;
  if (window.Mascot) $(".login-mascot", root).appendChild(window.Mascot.create({ size: 48, state: "idle" }));
  const form = $("form", root);
  const err = $(".pop-err", root);
  const submit = $("[type=submit]", root);
  const setMode = (m) => {
    mode = m;
    root.querySelectorAll("[data-mode]").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.mode === mode)));
    $("[data-invite]", root).hidden = mode !== "register";
    form.password.autocomplete = mode === "register" ? "new-password" : "current-password";
    form.password.placeholder = mode === "register" ? t("Минимум 8 символов") : "";
    submit.textContent = mode === "register" ? t("Зарегистрироваться") : t("Войти");
    err.textContent = "";
  };
  root.querySelectorAll("[data-mode]").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));
  $("[data-lang]", root).addEventListener("click", () => { setLang(lang() === "ru" ? "en" : "ru"); rerender(); });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    err.textContent = "";
    const email = form.email.value.trim();
    const password = form.password.value;
    if (!email || !password) { err.textContent = t("Введите email и пароль"); return; }
    if (mode === "register" && password.length < 8) { err.textContent = t("Пароль — минимум 8 символов"); return; }
    submit.disabled = true;
    try {
      if (mode === "register") await api.register(email, password, form.invite.value.trim(), form.remember.checked);
      else await api.login(email, password, form.remember.checked);
      form.password.value = "";
      await onLoggedIn();
    } catch (x) {
      err.textContent = x.status === 401 ? t("Неверный email или пароль") : errorText(x);
    } finally {
      submit.disabled = false;
    }
  });
  setMode("login");
  setTimeout(() => form.email.focus(), 0);
}
