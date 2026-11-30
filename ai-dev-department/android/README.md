# AIDD for Android

A window onto your AIDD server (`<server>/app/`) as an app: its own icon, the server's
address remembered, files attach from the phone, downloads go to «Загрузки», outside links
open in the browser. Everything runs on the server. Android 7+.

Build (no Gradle): `ANDROID_HOME=<sdk> bash build.sh` → `AIDD.apk`
(needs `platforms;android-34`, `build-tools;35.0.0`, JDK 17+).
Keep `aidd-release.keystore`: an update installs over the old app only with the same key.
To offer the APK in AIDD (Settings → Apps), copy it to `server/data/downloads/AIDD.apk`.
