# AIDD for Windows

A window onto your AIDD server: the same app as `https://<server>/app/` in the browser,
with native window buttons, its own taskbar icon and the server's address remembered.
Everything (sessions, keys, files, agents) stays on the server.

## Get it

- Settings → Apps → **Download** in AIDD itself (the server builds it with
  `deploy/build-desktop.sh`), or
- build here: `npm install && npm run build:win` → `dist/AIDD-win32-x64/` (zip it).

Unzip anywhere, run `AIDD.exe`, enter the server's address on the first start.
«Сменить сервер» in the app menu (☰) changes it later.

## Run from source

    npm install
    npm start
