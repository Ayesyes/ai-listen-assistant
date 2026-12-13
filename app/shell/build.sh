#!/bin/zsh
# 构建 AI 听读助手 菜单栏壳（Swift，无第三方依赖）
# 产物：build/AI听读助手.app，并注册到 LaunchServices（供系统服务菜单显示）
set -eu
cd "$(dirname "$0")"

register=true
desktop=false
case "${1:-}" in
  "") ;;
  --no-register) register=false ;;
  --desktop) register=false; desktop=true ;;
  *) echo "用法：./app/shell/build.sh [--no-register | --desktop]" >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then
  echo "用法：./app/shell/build.sh [--no-register | --desktop]" >&2
  exit 2
fi

echo "== 编译 Swift =="
mkdir -p build
stage="$(mktemp -d "$PWD/build/.pack.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
edition_flags=()
if $desktop; then
  [[ ! -f ../ai_reader/PUBLIC_PREVIEW ]] || exit 2
  edition_flags=(-D AI_READER_DESKTOP)
elif [[ -f ../ai_reader/PUBLIC_PREVIEW ]]; then
  edition_flags=(-D AI_READER_PUBLIC_PREVIEW)
fi
swiftc -O -swift-version 5 -file-prefix-map "$PWD"=. \
  "${edition_flags[@]}" \
  Sources/*.swift \
  -o "$stage/AI听读助手" \
  -framework AppKit -framework SwiftUI -framework WebKit -framework Carbon

echo "== 组装 .app =="
APP="$stage/AI听读助手.app"
BACKEND="$APP/Contents/Resources/backend/ai_reader"
mkdir -p "$APP/Contents/MacOS" "$BACKEND"
cp "$stage/AI听读助手" "$APP/Contents/MacOS/"
cp Info.plist "$APP/Contents/Info.plist"
if [[ -f ../ai_reader/PUBLIC_PREVIEW ]]; then
  plist="$APP/Contents/Info.plist"
  [[ "$(/usr/libexec/PlistBuddy -c 'Print :NSServices:0:NSMessage' "$plist")" == readToEndService ]]
  /usr/libexec/PlistBuddy -c 'Delete :NSServices:2' "$plist"
  /usr/libexec/PlistBuddy -c 'Delete :NSServices:0' "$plist"
fi
/usr/bin/rsync -r --exclude='__pycache__/' --include='*/' --include='*.py' \
  --include='/web/index.html' --include='/PUBLIC_PREVIEW' --exclude='*' ../ai_reader/ "$BACKEND/"

if $desktop; then
  # 免编译版与开发版使用独立标识，防止 macOS 把开发环境的菜单栏显示设置带到用户版。
  plutil -replace CFBundleIdentifier -string io.github.ayesyes.ai-listen-assistant "$APP/Contents/Info.plist"
  echo "== 生成首次设置清单和应用图标 =="
  "${AI_READER_PYTHON:-python3.11}" -B -I ../desktop/manifest.py > "$APP/Contents/Resources/Setup.json"
  swift ../desktop/Icon.swift "$stage/Reader.iconset"
  iconutil -c icns "$stage/Reader.iconset" -o "$APP/Contents/Resources/Reader.icns"
  /usr/libexec/PlistBuddy -c 'Add :CFBundleIconFile string Reader.icns' "$APP/Contents/Info.plist"
  # The downloadable build has an ordinary ad-hoc signature, with no custom trust requirements.
  chmod -R u+rwX,go+rX "$APP"
  codesign --force --sign - --timestamp=none "$APP"
else
echo "== 签名（本地 ad-hoc，稳定 bundle 标识供辅助功能授权复用） =="
# 默认 ad-hoc 的 designated requirement 只含 CDHash，每次编译都会变化，
# 导致 macOS 辅助功能授权失效。改为稳定的 bundle identifier，避免每次更新重授权。
printf 'designated => identifier "io.aireader.shell"\n' > "$stage/designated-requirement.txt"
codesign --force --deep -s - -r "$stage/designated-requirement.txt" "$APP"

fi

output="build/AI听读助手.app"
rm -rf "$output"
mv "$APP" "$output"
if ! $desktop; then
  mv "$stage/AI听读助手" "$stage/designated-requirement.txt" build/
fi
if $register; then
  echo "== 注册 LaunchServices =="
  LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
  "$LSREGISTER" -f "$output"
fi

echo "== 完成: $PWD/$output =="
