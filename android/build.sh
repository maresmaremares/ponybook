#!/bin/sh
# Build Ponybook.apk without gradle: aapt2 + javac + d8 + zipalign + apksigner.
set -e
cd "$(dirname "$0")"
SDK="$HOME/Android/Sdk"
BT="$SDK/build-tools/36.0.0"
PLATFORM="$SDK/platforms/android-36/android.jar"
KS="$(dirname "$0")/ponybook-release.keystore"

if [ ! -f "$KS" ]; then
    mkdir -p "$HOME/.android"
    keytool -genkeypair -keystore "$KS" -storepass android -keypass android \
        -alias androiddebugkey -dname "CN=Ponybook,O=Ponybook,C=US" \
        -keyalg RSA -keysize 2048 -validity 10000
fi

STAMP=$(date +%s)
OUT="build_$STAMP"
mkdir -p "$OUT/gen" "$OUT/obj"

"$BT/aapt2" compile --dir res -o "$OUT/res.zip"
"$BT/aapt2" link -o "$OUT/base.apk" -I "$PLATFORM" -A assets \
    --version-code 4 --version-name 1.3 \
    --manifest AndroidManifest.xml --java "$OUT/gen" "$OUT/res.zip"

JAVAC=/usr/lib/jvm/java-8-openjdk-amd64/bin/javac
"$JAVAC" -source 1.8 -target 1.8 -bootclasspath "$PLATFORM" \
    -classpath "$PLATFORM" -d "$OUT/obj" \
    "$OUT"/gen/com/bookvoice/app/R.java java/com/bookvoice/app/*.java

"$BT/d8" --release --lib "$PLATFORM" --min-api 26 \
    --output "$OUT" "$OUT"/obj/com/bookvoice/app/*.class

(cd "$OUT" && zip -q base.apk classes.dex)
"$BT/zipalign" -f 4 "$OUT/base.apk" "$OUT/aligned.apk"
"$BT/apksigner" sign --ks "$KS" --ks-pass pass:android \
    --out Ponybook.apk "$OUT/aligned.apk"
"$BT/apksigner" verify Ponybook.apk
cp Ponybook.apk ../bookvoice/web/static/Ponybook.apk
echo "OK: $(pwd)/Ponybook.apk (copied to web/static)"
