#!/usr/bin/env bash
set -euo pipefail

project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
tool_root="$project_root/.android-build"
java_home="${JAVA_HOME:-$tool_root/jdk/usr/lib/jvm/java-17-openjdk-amd64}"
sdk_root="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-$tool_root/sdk}}"
gradle_home="${GRADLE_USER_HOME:-$tool_root/gradle-home}"
gradle_bin="$tool_root/gradle/gradle-8.11.1/bin/gradle"
aapt2_bin="$sdk_root/build-tools/35.0.0/aapt2"
source_apk="$project_root/android/app/build/outputs/apk/debug/app-debug.apk"
target_apk="$project_root/dist/ticket-plan-hyperos-arm64-v1.0.3-debug.apk"

for required in "$java_home/bin/java" "$gradle_bin" "$aapt2_bin"; do
    if [[ ! -x "$required" ]]; then
        echo "缺少构建工具：$required" >&2
        exit 1
    fi
done

export JAVA_HOME="$java_home"
export ANDROID_HOME="$sdk_root"
export ANDROID_SDK_ROOT="$sdk_root"
export GRADLE_USER_HOME="$gradle_home"
export PATH="$JAVA_HOME/bin:$PATH"

"$gradle_bin" \
    -p "$project_root/android" \
    :app:assembleDebug \
    --offline \
    --console=plain \
    -Pandroid.aapt2FromMavenOverride="$aapt2_bin"

mkdir -p "$project_root/dist"
cp "$source_apk" "$target_apk"
(cd "$project_root/dist" && sha256sum "${target_apk##*/}") > "$target_apk.sha256"

"$sdk_root/build-tools/35.0.0/apksigner" verify --verbose "$target_apk"
ls -lh "$target_apk" "$target_apk.sha256"
