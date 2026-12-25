#!/usr/bin/env bash
# Builds the APK in Docker. Output: dist/yolodesk.apk
#   ./build.sh            -> release (debug key unless signing env vars are set)
#   ./build.sh debug      -> debug
set -euo pipefail
cd "$(dirname "$0")"

IMAGE=holodeck-apk-builder
VARIANT="${1:-release}"
TASK="assemble${VARIANT^}"

docker build -t "$IMAGE" .
docker volume create holodeck-gradle-cache >/dev/null

docker run --rm \
  -u "$(id -u):$(id -g)" \
  -e HOME=/gradle-cache/home \
  -e ANDROID_USER_HOME=/gradle-cache/home/.android \
  -e JAVA_TOOL_OPTIONS=-Duser.home=/gradle-cache/home \
  -e YOLODESK_SIGNING_KEYSTORE="${YOLODESK_SIGNING_KEYSTORE:-}" \
  -e YOLODESK_SIGNING_KEYSTORE_PASSWORD="${YOLODESK_SIGNING_KEYSTORE_PASSWORD:-}" \
  -e YOLODESK_SIGNING_KEY_ALIAS="${YOLODESK_SIGNING_KEY_ALIAS:-}" \
  -e YOLODESK_SIGNING_KEY_PASSWORD="${YOLODESK_SIGNING_KEY_PASSWORD:-}" \
  -e YOLODESK_VERSION_CODE="${YOLODESK_VERSION_CODE:-}" \
  -e YOLODESK_VERSION_NAME="${YOLODESK_VERSION_NAME:-}" \
  -v "$PWD":/project \
  -v holodeck-gradle-cache:/gradle-cache \
  "$IMAGE" gradle --no-daemon "$TASK"

mkdir -p dist
cp "app/build/outputs/apk/$VARIANT/app-$VARIANT.apk" dist/yolodesk.apk
echo "Done: $PWD/dist/yolodesk.apk"
