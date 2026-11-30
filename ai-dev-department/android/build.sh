#!/bin/bash
# Build AIDD.apk (Android 7+) without Gradle: aapt2 → javac → d8 → zipalign → apksigner.
#   ANDROID_HOME=/path/to/sdk bash android/build.sh      (needs platforms;android-34, build-tools;35.0.0, JDK 17+)
# The signing key is android/aidd-release.keystore (made on the first build, never committed):
# keep it — an update installs over the old app only when signed with the same key.
set -euo pipefail
cd "$(dirname "$0")"
SDK="${ANDROID_HOME:?set ANDROID_HOME to the Android SDK}"
BT="$SDK/build-tools/35.0.0"
JAR="$SDK/platforms/android-34/android.jar"
OUT=build
rm -rf "$OUT" && mkdir -p "$OUT/res" "$OUT/classes" "$OUT/dex"
"$BT/aapt2" compile --dir res -o "$OUT/res.zip"
"$BT/aapt2" link -o "$OUT/base.apk" -I "$JAR" --manifest AndroidManifest.xml -A assets "$OUT/res.zip" --java "$OUT/gen" --min-sdk-version 24 --target-sdk-version 34
javac -nowarn -Xlint:-options -source 8 -target 8 -bootclasspath "$JAR:$BT/core-lambda-stubs.jar" -d "$OUT/classes" $(find src "$OUT/gen" -name '*.java')
"$BT/d8" --min-api 24 --lib "$JAR" --output "$OUT/dex" $(find "$OUT/classes" -name '*.class')
cp "$OUT/base.apk" "$OUT/unsigned.apk"
(cd "$OUT/dex" && zip -q ../unsigned.apk classes.dex)
"$BT/zipalign" -f -p 4 "$OUT/unsigned.apk" "$OUT/aligned.apk"
KS="${AIDD_KEYSTORE:-aidd-release.keystore}"
if [ ! -f "$KS" ]; then
  keytool -genkeypair -keystore "$KS" -alias aidd -keyalg RSA -keysize 2048 -validity 10000 \
    -storepass aidd-local -keypass aidd-local -dname "CN=AIDD" >/dev/null 2>&1
fi
"$BT/apksigner" sign --ks "$KS" --ks-pass pass:aidd-local --key-pass pass:aidd-local --out AIDD.apk "$OUT/aligned.apk"
"$BT/apksigner" verify AIDD.apk && echo "Ready: $(pwd)/AIDD.apk"
