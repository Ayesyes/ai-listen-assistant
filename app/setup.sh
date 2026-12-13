#!/bin/bash
set -euo pipefail

download_model=false
case "${1:-}" in
    "") ;;
    --download-model) download_model=true ;;
    -h|--help)
        echo "用法：./app/setup.sh [--download-model]"
        echo "使用原生 arm64 Python 3.11。可用 AI_READER_PYTHON 指定解释器路径。"
        exit 0
        ;;
    *) echo "未知参数：$1。运行 ./app/setup.sh --help。" >&2; exit 2 ;;
esac
if [[ $# -gt 1 ]]; then
    echo "用法：./app/setup.sh [--download-model]" >&2
    exit 2
fi

cd "$(dirname "$0")"
umask 077
python="${AI_READER_PYTHON:-python3.11}"
if ! command -v "$python" >/dev/null; then
    echo "请先安装原生 arm64 Python 3.11，或使用 AI_READER_PYTHON 指定路径。" >&2
    exit 1
fi

runtime_dir="$("$python" -B -E - <<'PY'
import platform
import sys

if (sys.platform != "darwin" or platform.machine() != "arm64"
        or int(platform.mac_ver()[0].split(".")[0]) < 26
        or sys.version_info[:2] != (3, 11)):
    sys.exit("当前依赖要求 Apple 芯片、macOS 26 或更新版本和原生 arm64 Python 3.11。")

from ai_reader import paths

runtime = paths.assert_outside_workspace(paths.runtime_dir())
paths.ensure_dir(runtime.parent)
print(runtime.resolve())
PY
)"

"$python" -B -E -m venv "$runtime_dir"
runtime_python="$runtime_dir/bin/python"
"$runtime_python" -B -E -m pip --disable-pip-version-check install --only-binary=:all: -r requirements.lock.txt
"$runtime_python" -B -E -m pip --disable-pip-version-check check

if $download_model; then
    "$runtime_python" -B -E install_model.py
fi

echo "Python 运行环境：$runtime_python"
echo "构建菜单栏应用：./app/shell/build.sh"
