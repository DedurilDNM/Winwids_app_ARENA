# AIDD — контекст проекта для нового чата с ИИ

Этот файл даёт ИИ-ассистенту всё, что нужно знать о проекте, чтобы продолжить работу без истории
переписки. Актуально на коммит ветки `ccr-962c893d-ko3ac4` от 29.11.2026.

## Кто и как работает

- Владелец — Артём: студент, разработчик, 3D-художник. Пишет по-русски, часто с телефона.
- Ответы — коротко и по делу, по-русски. Подробности — только если он просит.
- Ассистент работает как ведущий разработчик: план → изучение → реализация по шагам → тесты на каждом
  этапе → коммит и пуш → короткий отчёт с командой обновления сервера.
- Сообщения коммитов — по-английски, без идентификаторов моделей.

## Обязательные правила (договорённости с владельцем)

1. **Секреты никогда не в чат и не в код.** Ключи API, GitHub-токены — только в интерфейсе приложения
   (хранятся зашифрованными). Если владелец показал ключ в чате — посоветовать перевыпустить.
2. **Браузерная часть выключена и не включается.** Хостинг (InstaBox) предупредил о запрете
   мультиаккаунтного браузерного ПО (Camoufox) и «фарма». Camoufox удалён с сервера,
   `BROWSER_ENABLED=false` по умолчанию. Не предлагать обход лимитов через много IP/аккаунтов,
   анонимные эндпоинты и т.п. Ключи провайдеров — только свои, в пределах их квот.
3. **Не читать и не выводить адрес/заголовок/текст страницы сервиса браузерного движка** (старое правило
   владельца; в коде сервис задаётся только `SERVICE_URL` в `.env`, его название в коде не упоминается).
4. Личные данные владельца (e-mail и т.п.) не передавать во внешние сервисы.

## Что это за продукт

**AIDD (AI Dev Department)** — веб-приложение (PWA) «отдел ИИ-агентов». Пользователь пишет задачу в чат
(как в Claude/ChatGPT), агенты пишут код, документы, прототипы, работают с GitHub-репозиторием и
показывают шаги прямо в чате. Тёмный интерфейс в стиле приложения Claude и opencode.

### Главные возможности
- **Чаты**: режимы «Отдел» (ведущий + суб-агенты по ролям), «Один агент», «План», «Super agent».
  Продолжение разговора в том же чате. Вложения файлов (`uploads/`). Черновик сообщения сохраняется.
- **Super agent** (для больших многочасовых задач): ведущий пишет план — части с критериями приёмки,
  зависимостями и скиллами (из библиотеки, только нужные части; новый скилл — только пунктом плана) →
  пользователь жмёт «Утвердить и запустить» (или пишет «ок»; любое другое сообщение — правка плана) →
  исполнители параллельно (`SUPER_PARALLEL`) в изолированных копиях папки чата (`data/workspaces/chat-N.super/`)
  → у каждой части обязательные тесты + ревьюер (только чтение) и доработка (`SUPER_REVIEW_ROUNDS`) →
  сложные части строят 2 модели, судья выбирает (`SUPER_CANDIDATES`) → слияние (git apply --3way, конфликты
  разрешает Интегратор) → финальная проверка всех критериев и исправления → короткий отчёт и, если это
  сервис/прототип, ссылка «пощупать». Переживает перезапуск (состояние `data/super/run-N.json`).
  Упал / остановлен / не все части вошли → «Продолжить с места остановки» (или «продолжай»): новый ход
  (фаза `continue`) берёт состояние и копии упавшего, готовые части не пересобирает, план не переписывает.
  Второй вариант сложной части не берёт провайдеров с маленьким лимитом запроса (Groq free) и тех,
  у кого все ключи в лимите.
  Код: `server/app/agents/super_agent.py`, `sandbox.py` (копии; интерфейс Sandbox для будущих VM-песочниц).
- **Превью** (инструмент Preview): агент запускает сервис в песочнице (`$PORT`, 127.0.0.1), в чате карточка
  «Открыть / Показать здесь». Ссылка подписана (HMAC, `PREVIEW_LINK_HOURS`), прокси
  `/api/chats/{id}/app/...` отдаёт страницу с CSP sandbox (без доступа к токенам AIDD), переписывает
  абсолютные пути, shim для fetch/XHR/localStorage/cookie. Простаивающие останавливаются
  (`PREVIEW_IDLE_MINUTES`), после перезапуска сервиса поднимаются по первой ссылке. Код:
  `server/app/agents/preview.py`, `server/app/api/previews.py`.
- **Выбор модели** в чате (меню с поиском, группы по агрегаторам) и **«Мышление»** на сообщение:
  Авто / low / medium / high / xhigh / max.
- **Файлы в чате**: агент шлёт файлы (SendFile) — HTML-прототип открывается живым (в песочнице),
  картинки, PDF, таблицы (xlsx/csv), документы Word/PowerPoint на скачивание.
- **Скриншоты**: агент снимает свои страницы (Screenshot, компьютер 1440×900 и телефон 390×844),
  видит картинки и правит вёрстку. Chromium (Playwright `chromium-headless-shell`).
- **Изменения**: снимки папки чата (отдельный git `.aidd-git`), панель «Изменения» с diff, архив .zip.
- **GitHub**: чат на репозитории — клон, ветка `aidd/chat-N`, коммит на каждый ход, кнопка PR.
  Токен GitHub — fine-grained (Contents RW, Pull requests RW). `screenshots/`, `uploads/`, `.home/` не коммитятся.
- **Котёл ключей**: ключи любых агрегаторов в общем пуле, ротация: при лимите/кончились кредиты/ключ
  отклонён — следующий ключ; ограниченные ключи перепроверяются раз в 5 минут и возвращаются.
  Все ключи провайдера в лимите — ход не прерывается: прокси движка сразу отдаёт запрос запасной модели
  роли, а если запасных нет — самой сильной модели провайдера со свободным ключом (`ENGINE_AUTO_FALLBACK`).
  Уходит вся история; выбрасываются только thinking-блоки (их подпись чужая модель не примет).
  До конца хода запросы идут на сработавшую модель; в чате — заметка «Модель … недоступна — работаю на …».
  Так же ход переходит на другую модель, когда провайдер отклонил запрос (403/402/422), не отвечает (5xx после
  повторов) или вместо API ответила веб-страница: блок защиты сайта (Cloudflare «Attention Required!», «Just a
  moment...») — ключ не портится; страница сайта у ключа «Свой» — ключ уходит из пула с причиной «адрес не API».
  Прокси никогда не отдаёт Claude Code 401/403 (он показывает их как «Failed to authenticate»); шаг Super agent,
  прерванный сбоем API, повторяется после паузы (`SUPER_STEP_RETRIES`, `SUPER_STEP_RETRY_SECONDS`).
- **Радар** (`#/radar`): лента новостей ИИ (RSS OpenAI, Google, DeepMind, Mistral, Together, Hugging Face,
  Cloudflare, GitHub, Simon Willison; новые модели OpenRouter; изменения страниц лимитов Groq/Gemini/OpenRouter) и
  каталог сервисов с API-ключами (лимиты RPM/RPD/токены, пробный период, нужна ли карта, как получить ключ,
  кнопка «В котёл» с подставленным провайдером/адресом). Сервер читает источники раз в час условными GET
  (ETag → 304), новое с прошлого визита подсвечено, счётчик в боковой панели. Код: `server/app/radar/`
  (каталог — `catalog.json`, у записей источник и дата), `server/app/api/radar.py`, `ui/js/views/radar.js`.
  Настройки: `RADAR_ENABLED`, `RADAR_REFRESH_MINUTES`.
- **Веб-поиск** (Настройки → «Веб-поиск»): инструмент WebSearch у агентов обоих движков (у Claude Code —
  `mcp__aidd__WebSearch`, его встроенный WebSearch с не-Anthropic моделями не работает). Ключи Tavily, Exa,
  Brave, LangSearch, Firecrawl, Serper и адрес своего SearXNG; поиск идёт по порядку списка, ключ в лимите
  отдыхает `SEARCH_LIMIT_HOURS` и возвращается сам, отклонённый — до «Проверить»; последний вариант —
  DuckDuckGo без ключа. Код: `server/app/websearch/`, `server/app/api/search.py`, раздел в `ui/js/views/settings.js`.
- **Модели и роли**: Оркестратор, Архитектор, Кодер, Ревьюер, Тестер, Интегратор — у каждой модель,
  «Усилие», инструменты, скиллы, свои инструкции. Автоподбор (сильнейшая — ведущей, далее по убыванию,
  с запасными моделями) не трогает роли, выбранные вручную.
- **Скиллы** как в Claude Code (папка со SKILL.md): встроенные (docx, xlsx, pptx, pdf, html-prototype,
  frontend-design, code-review, write-tests, debugging), свои (текст, .zip, любая ссылка GitHub —
  находит все SKILL.md), кнопка «Официальные скиллы Anthropic» (github.com/anthropics/skills).

### Два движка агентов
1. **Claude Code (основной)** — `server/app/engine/`. На каждое сообщение запускается настоящий
   `claude -p --output-format stream-json` в папке чата, в песочнице bubblewrap (видна только папка чата;
   данные сервера, `.env`, домашняя папка скрыты). HOME = `.home` чата, сессия продолжается (`--resume`).
   - `proxy.py` — модельный прокси `/api/llm-proxy/<токен хода>`: ключи берутся из котла, Claude Code
     ключей не видит. Агрегаторам с Anthropic-форматом — напрямую, остальным — перевод.
   - `translate.py` — перевод Anthropic Messages ↔ OpenAI chat completions (поток, вызовы инструментов).
     Так Claude Code работает и на Groq, Gemini, Mistral, OpenRouter и др. Теряется: thinking/effort, кэш, веб-поиск.
   - `mcp_server.py` — MCP-сервер «aidd» с инструментами SendFile и Screenshot.
   - `claude_code.py` — запуск, роли → агенты Claude Code (`--agents`, у каждой своя модель), `--effort`,
     `--fallback-model`, `--autocompact 160000` (иначе для незнакомого имени модели окно считается 1M и
     токены улетают), WebSearch выключен для агрегаторов (это серверный инструмент Anthropic),
     текст задачи передаётся после `--`, события stream-json → события чата.
   - Журнал по каждому вызову модели: `grep "Engine call\|Engine proxy" server/data/uvicorn.log`.
2. **Встроенные агенты** — `server/app/agents/` (runtime, department, tools, skills, llm). Работают, если
   Claude Code не установлен или выбран «Встроенный» движок.

Выбор: Настройки → Модели и роли → «Движок» (Авто / Claude Code / Встроенный).

### Агрегаторы (провайдеры)
`server/app/agents/providers.py`: OpenRouter, Anthropic, OpenAI, Groq, DeepSeek, Together, Mistral,
Google Gemini, xAI, Cerebras, Fireworks, **«Свой (OpenAI-совместимый)»** (адрес из ключа, обычно
`https://host/v1`; можно несколько «Своих» — котёл не смешивает их: модель идёт туда, где она есть),
**FreeLLMAPI** (локальный маршрутизатор бесплатных тарифов).
- У владельца: AnyModel (`https://anymodel.org/v1`, модели вида `cc/claude-opus-5-5`, есть Anthropic-формат,
  но медленный, без кэша) и dahl.global (`https://inference.dahl.global/v1`, только OpenAI-формат,
  бывает «all hosts are at capacity»).
- **FreeLLMAPI** (github.com/tashfeenahmed/freellmapi, MIT): отдельный сервис `freellmapi` на
  `127.0.0.1:3001`, ставится `deploy/install-freellmapi.sh`. Панель — только через туннель
  (`cloudflared tunnel --url http://127.0.0.1:3001` временно, или `ssh -L 3001:127.0.0.1:3001`).
  В панели: свои ключи провайдеров (Gemini, Groq, Cerebras, Mistral, OpenRouter…), вкладка
  «Ключи → Единый ключ API» → `freellmapi-…` вставить в приложение. Модель `auto`.

## Устройство кода

```
ai-dev-department/
  server/                 FastAPI + SQLAlchemy (async SQLite), Python 3.13
    app/main.py           приложение, роутеры, CSP, раздача ui/ (/app) и web/ (/classic) с версией в адресах, /download/*
    app/config.py         настройки (.env): ENGINE*, AGENT_*, KEYPOOL_*, BROWSER_ENABLED, GITHUB_GIT_URL…
    app/models.py         User(engine), ApiKey, AgentRole(tools_seen), AgentRun(mode, model, effort), Chat(repo, branch, pr_url, engine_session)…
    app/api/              keys.py (котёл, /models/all), department.py (роли, скиллы, /api/engine), chats.py, github.py…
    app/agents/           keypool, llm, providers, runtime, department, tools, skills(+skills_builtin), screenshot, snapshots, repo, model_picker,
                          super_agent (режим Super agent), sandbox (изолированные копии), preview (запуск сервисов)
    app/api/previews.py   подписанные ссылки и прокси превью
    app/engine/           claude_code, proxy, translate, mcp_server
    tests/                pytest (~265 тестов; test_engine, test_translate, test_screenshots, test_chats…)
  ui/                     ОСНОВНОЙ клиент на /app/ — дизайн «AIDD Desktop» (прототип дизайнера, маскот Сова),
                          настоящий API, RU/EN (js/i18n.js), телефонная вёрстка (css/mobile.css), PWA.
    js/app.js             каркас: заголовок, боковая панель (сессии по репозиториям), меню пользователя
                          (только Настройки · Язык · Выйти), маршруты
    js/views/session.js   новая сессия (движок + сервер) и сессия: события → шаги, суб-агенты, план, вложения,
                          панель изменений, PR; js/composer.js — поле ввода, репозиторий/ветка/модель/мышление/режим
    js/views/pages.js     поиск, артефакты (/api/chats/artifacts), плагины (скиллы, встроенные интеграции)
    js/views/settings.js  ключи, модели и роли, движок, GitHub, профиль, язык, приложения (скачать для Windows)
    Разметка — строки, всё с сервера через esc() (и markdown()); CSP: скрипты только свои, стили inline можно.
  desktop/                приложение для Windows (Electron): окно на <сервер>/app/, адрес сервера при первом
                          запуске, кнопки окна поверх заголовка. Сборка: deploy/build-desktop.sh (на сервере) →
                          Настройки → Приложения → Скачать (/download/AIDD-Windows.zip)
  web/                    классический клиент на /classic/ (старый): vanilla JS, h()-хелпер, только textContent
    js/views/chat.js      чат, композер, вложения, изменения
    js/views/department.js  ключи, роли, движок, скиллы
    js/models.js          меню моделей с поиском
    sw.js                 service worker (network-first)
    tests/                e2e на Playwright: e2e-chat, e2e-dept, e2e-engine (настоящий Claude Code),
                          e2e-engine-openai; fake_llm.py — подставной агрегатор (OpenAI и Anthropic форматы)
  deploy/                 install.sh, install-service.sh (systemd aidd), install-freellmapi.sh, cleanup.sh, setup-cloudflare.sh,
                          fix-1033.sh (надёжность туннеля, сторож), build-desktop.sh (сборка AIDD.exe)
  API_DEPARTMENT_PLAN.md  подробная документация API-отдела, движка, скриншотов, FreeLLMAPI
```

Старая часть проекта (фазы 1–5, «Проекты (браузер)», браузерные аккаунты, VNC) — исторически
управляла веб-интерфейсом ИИ-сервиса через браузер. Сейчас **выключена** (см. правила).

## Сервер владельца

- InstaBox, пользователь `user`, проект в `/opt/Winwids_app_ARENA`, ветка `ccr-962c893d-ko3ac4`.
- Сервисы: `aidd` (uvicorn 127.0.0.1:8000), `cloudflared-aidd` (туннель на домен), `freellmapi` (3001).
- Claude Code установлен: `~/.local/bin/claude` (2.1.x). bubblewrap установлен.
- Обновление:
  ```
  cd /opt/Winwids_app_ARENA && git pull origin ccr-962c893d-ko3ac4 && git log --oneline -1 && sudo systemctl restart aidd
  ```
- Ошибка Cloudflare 1033: `sudo bash ai-dev-department/deploy/fix-1033.sh` (диагноз + две копии туннеля + лимит памяти
  приложению + swap + сторож каждые 30 с). Что делал сторож: `journalctl -t aidd-watchdog`.
- Логи: `server/data/uvicorn.log`; `journalctl -u freellmapi`.

## Тесты (как проверять изменения)

```
cd ai-dev-department/server && python -m pytest -q -p no:cacheprovider        # ~11 минут
python3 web/tests/fake_llm.py 9200 &
FRESH=1 web/tests/e2e-server.sh && NODE_PATH=$(npm root -g) ADMIN_PASSWORD=adminpass123 node web/tests/e2e-ui.mjs    # основной клиент: ПК + телефон
FRESH=1 web/tests/e2e-server.sh && NODE_PATH=$(npm root -g) ADMIN_PASSWORD=adminpass123 node web/tests/e2e-chat.mjs  # классический (/classic)
FRESH=1 ENGINE=claude_code web/tests/e2e-server.sh && ... node web/tests/e2e-engine.mjs   # и e2e-engine-openai.mjs
```
В тестах движок по умолчанию `native`, браузерная часть включена только с фейковым Camoufox.

## Известные ограничения и открытые вопросы

- AnyModel медленный (первый байт 6–45 с на шаг, «hi» однажды 7 минут), без кэша → долго и дорого.
  Решение — быстрый агрегатор для ведущей модели или официальный ключ Anthropic.
- Бесплатные модели (FreeLLMAPI, Groq, Gemini Flash) слабее Claude: для лёгких ролей, не для ведущего.
- Встроенный WebSearch Claude Code с агрегаторами недоступен — агенты ищут через свой `mcp__aidd__WebSearch`
  (Настройки → «Веб-поиск»). Проверка с сервера тем же путём, что у агентов:
  `cd server && sudo -u "$(stat -c %U data)" .venv/bin/python -m app.websearch "запрос"`.
- Возможные следующие шаги: убрать из интерфейса пункты браузерной части; бесплатные модели для
  служебных запросов; скриншоты реальных сайтов только через фильтрующий прокси.
