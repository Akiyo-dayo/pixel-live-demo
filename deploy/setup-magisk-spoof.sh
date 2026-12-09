#!/usr/bin/env bash
# Enable Layer-2 System Fingerprint Spoofing (Magisk + resetprop) on Android Emulator AVD
# Works with official google_apis_playstore x86_64 images via rootAVD ramdisk patching.
set -euo pipefail

ANDROID_HOME="${ANDROID_HOME:-/opt/android-sdk}"
SYS_IMG_REL="${SYS_IMG_REL:-system-images/android-34/google_apis_playstore/x86_64/ramdisk.img}"
ROOTAVD_DIR="${ROOTAVD_DIR:-/opt/pixel-demo/rootAVD}"
ADB_BIN="$ANDROID_HOME/platform-tools/adb"
SERIAL="${ANDROID_SERIAL:-emulator-5554}"

echo "[1/5] Checking emulator status..."
if ! "$ADB_BIN" -s "$SERIAL" get-state >/dev/null 2>&1; then
  echo "ERROR: Emulator $SERIAL is not running. Start pixel-avd.service first."
  exit 1
fi

RAMDISK_FULL="$ANDROID_HOME/$SYS_IMG_REL"
if [ ! -f "$RAMDISK_FULL" ]; then
  echo "ERROR: Ramdisk not found at $RAMDISK_FULL"
  echo "Set SYS_IMG_REL if you use a different Android API / ABI."
  exit 1
fi

echo "[2/5] Preparing rootAVD in $ROOTAVD_DIR..."
if [ ! -d "$ROOTAVD_DIR/.git" ]; then
  git clone --depth 1 https://gitlab.com/newbit/rootAVD.git "$ROOTAVD_DIR"
else
  git -C "$ROOTAVD_DIR" pull --ff-only || true
fi

echo "[3/5] Patching $SYS_IMG_REL with Magisk (creates .backup automatically)..."
export ANDROID_HOME
export ANDROID_SDK_ROOT="$ANDROID_HOME"
export PATH="$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$PATH"
pushd "$ROOTAVD_DIR" >/dev/null
chmod +x rootAVD.sh
./rootAVD.sh "$SYS_IMG_REL"
popd >/dev/null

echo "[4/5] Restarting pixel-avd.service to boot patched Magisk ramdisk..."
systemctl restart pixel-avd.service
for i in $(seq 1 90); do
  sleep 2
  if [ "$("$ADB_BIN" -s "$SERIAL" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = "1" ]; then
    echo "Emulator booted after $((i*2))s."
    break
  fi
done
sleep 4

echo "[5/5] Verifying Magisk su & resetprop availability..."
if "$ADB_BIN" -s "$SERIAL" shell su -c "id && resetprop ro.product.model" 2>/dev/null; then
  echo ""
  echo "SUCCESS: Magisk + resetprop is active!"
  if [ -f /opt/pixel-demo/data/99-device-spoof.sh ]; then
    echo "Applying existing device spoof script..."
    "$ADB_BIN" -s "$SERIAL" push /opt/pixel-demo/data/99-device-spoof.sh /data/local/tmp/99-device-spoof.sh
    "$ADB_BIN" -s "$SERIAL" shell "su -c 'mkdir -p /data/adb/post-fs-data.d && cp /data/local/tmp/99-device-spoof.sh /data/adb/post-fs-data.d/99-device-spoof.sh && chmod 755 /data/adb/post-fs-data.d/99-device-spoof.sh && sh /data/adb/post-fs-data.d/99-device-spoof.sh'"
    echo "Current spoofed props:"
    "$ADB_BIN" -s "$SERIAL" shell "getprop ro.product.brand; getprop ro.product.model; getprop ro.build.fingerprint"
  fi
else
  echo ""
  echo "NOTE: First Magisk boot may require opening Magisk app once to complete environment setup,"
  echo "or running: adb shell su -c 'magisk --install-module' / rebooting once more."
fi
