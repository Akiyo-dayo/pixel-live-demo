#!/usr/bin/env bash
set -euo pipefail

export ANDROID_HOME="${ANDROID_HOME:-/opt/android-sdk}"
export ANDROID_SDK_ROOT="${ANDROID_SDK_ROOT:-/opt/android-sdk}"
export PATH="$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$PATH"
export HOME="${HOME:-/root}"

source /opt/pixel-demo/avd_env.conf 2>/dev/null || true
AVD_NAME="${AVD_NAME:-pixel_demo}"
AVD_MEMORY="${AVD_MEMORY:-6144}"
AVD_CORES="${AVD_CORES:-4}"
PHONE_NUMBER="${PHONE_NUMBER:-14155550199}"
NO_SIM="${NO_SIM:-0}"

"$ANDROID_HOME/platform-tools/adb" start-server >/dev/null 2>&1 || true

SIM_ARGS=()
if [ "$NO_SIM" = "1" ]; then
  SIM_ARGS+=(-no-sim)
else
  SIM_ARGS+=(-phone-number "${PHONE_NUMBER}")
fi

exec "$ANDROID_HOME/emulator/emulator" \
  -avd "${AVD_NAME}" \
  -no-window \
  -no-audio \
  -no-boot-anim \
  -no-snapshot \
  -gpu swiftshader_indirect \
  -memory "${AVD_MEMORY}" \
  -cores "${AVD_CORES}" \
  -camera-back webcam0 \
  -camera-front webcam0 \
  "${SIM_ARGS[@]}" \
  -dns-server 8.8.8.8,1.1.1.1 \
  -port 5554 \
  -grpc 8554
