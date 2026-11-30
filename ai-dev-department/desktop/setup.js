// The first start (and «Сменить сервер»): the address of the AIDD server.
const en = !String(navigator.language || "").toLowerCase().startsWith("ru");
const T = en ? {
  lead: "Enter the address of your AIDD server — the one you open in the browser.", label: "Server address", go: "Connect",
  note: "Sessions, keys and files live on the server; the app is only a window to it.", checking: "Checking…",
  "bad-address": "This is not a web address.", unreachable: "The server does not answer. Check the address and the connection.",
  "not-aidd": "Something answers there, but it is not an AIDD server.", failed: "Could not open the server: {r}. Check the connection or the address.",
} : {
  checking: "Проверяю…", "bad-address": "Это не похоже на адрес сайта.", unreachable: "Сервер не отвечает. Проверьте адрес и интернет.",
  "not-aidd": "По этому адресу отвечает что-то, но не сервер AIDD.", failed: "Не удалось открыть сервер: {r}. Проверьте интернет или адрес.",
};
if (en) { document.documentElement.lang = "en"; document.querySelectorAll("[data-t]").forEach((el) => { if (T[el.dataset.t]) el.textContent = T[el.dataset.t]; }); }
const params = new URLSearchParams(location.search);
const input = document.getElementById("server");
const err = document.querySelector(".err");
const btn = document.querySelector("button");
input.value = params.get("server") || "";
if (params.get("reason")) err.textContent = (T.failed).replace("{r}", params.get("reason"));
input.focus();
document.querySelector("form").addEventListener("submit", async (e) => {
  e.preventDefault();
  btn.disabled = true;
  err.textContent = T.checking;
  const res = await window.aiddDesktop.saveServer(input.value);
  if (!res.ok) { err.textContent = T[res.error] || res.error; btn.disabled = false; }
});
