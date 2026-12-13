#!/bin/bash
# Maintainers only. Builds a distributable with no personal environment or model.
set -euo pipefail
cd "$(dirname "$0")"
umask 022
export COPYFILE_DISABLE=1
export PYTHONDONTWRITEBYTECODE=1
export AI_READER_PYTHON="${AI_READER_PYTHON:-python3.11}"
"$AI_READER_PYTHON" -c "import ds_store" || { echo "打包环境需要 ds-store 1.3.4"; exit 1; }
../shell/build.sh --desktop
source="../shell/build/AI听读助手.app"
codesign --verify --deep --strict "$source"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
image="$stage/image"
mkdir "$image"
ditto --norsrc --noextattr --noacl "$source" "$image/AI听读助手.app"
ln -s /Applications "$image/Applications"
cp 安装说明.txt "$image/安装与升级说明.txt"
chmod 644 "$image/安装与升级说明.txt"
"$AI_READER_PYTHON" - "$image" <<'PY'
from ds_store import DSStore
from pathlib import Path
import sys
with DSStore.open(str(Path(sys.argv[1])/'.DS_Store'),'w+') as store:
    store['.']['vSrn']=('long',1)
    store['.']['bwsp']={'ShowStatusBar':False,'ShowTabView':False,'ShowToolbar':False,
                         'ShowSidebar':False,'ShowPathbar':False,
                         'WindowBounds':'{{210, 180}, {620, 310}}', 'SidebarWidth':0}
    store['.']['icvp']={'arrangeBy':'none','backgroundType':0, 'viewOptionsVersion':1,
                        'gridSpacing':100.0,'gridOffsetX':0.0,'gridOffsetY':0.0,'iconSize':84.0,
                        'textSize':14.0,'labelOnBottom':True,'showIconPreview':False,
                        'showItemInfo':False, 'scrollPositionX':0.0,'scrollPositionY':0.0}
    store['.']['vstl']=('type',b'icnv')
    for f, position in [('AI听读助手.app',(146,82)),('Applications',(473,82)),('安装与升级说明.txt',(310,198))]:
        store[f]['Iloc']=position
PY
name="AI-Listen-Assistant-macOS-arm64.dmg"
output="../shell/build/$name"
hdiutil create -quiet -fs HFS+ -volname "AI 听读助手 18 · 升级先读说明" -format UDZO -srcfolder "$image" "$stage/$name"
hdiutil verify -quiet "$stage/$name"
mv "$stage/$name" "$output"
(cd ../shell/build && shasum -a 256 "$name" > "$name.sha256")
echo "$output"
