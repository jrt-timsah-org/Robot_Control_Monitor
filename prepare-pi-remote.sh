#!/bin/sh
set -eu

project_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
cd "$project_dir"

python_base_ready() {
    [ -x .venv/bin/python ] && .venv/bin/python -c '
from importlib.util import find_spec
import tkinter
assert all(find_spec(name) is not None for name in ("cv2", "PIL", "pygame", "torch", "torchvision", "ultralytics"))
' >/dev/null 2>&1
}

# The bundled NCNN model runs through the light ncnn package instead of PyTorch.
ncnn_ready() {
    [ ! -d models/robot_panel/best_ncnn_model ] ||
        .venv/bin/python -c 'import ncnn' >/dev/null 2>&1
}

# ncnn is optional: without it the app falls back to PyTorch, which runs hotter.
install_ncnn() {
    if ! python_base_ready || ncnn_ready; then
        return 0
    fi
    if [ -d offline/wheels ] && .venv/bin/python -m pip install -q --no-index --only-binary=:all: \
        --find-links offline/wheels ncnn >/dev/null 2>&1; then
        return 0
    fi
    if [ "${ROBOT_MONITOR_OFFLINE:-0}" != 1 ]; then
        printf '軽量推論エンジン (ncnn) を Pi にインストールします。\n'
        if .venv/bin/python -m pip install --only-binary=:all: 'ncnn>=1.0.20240000'; then
            return 0
        fi
    fi
    printf 'ncnn をインストールできないため、PyTorch で推論します（CPU負荷と発熱が増えます）。\n' >&2
}

display_ready() {
    for executable in Xtigervnc xinit xauth mcookie flock xset; do
        command -v "$executable" >/dev/null || return 1
    done
}

install_ncnn
if python_base_ready && display_ready; then
    exit 0
fi

printf '仮想画面に必要なパッケージを Pi にセットアップします。必要に応じて sudo の入力が表示されます。\n'
set -- offline/debs/*.deb
if [ -f "$1" ]; then
    if python_base_ready; then
        sudo dpkg -i "$@"
    elif [ -d offline/wheels ]; then
        ./setup-offline.sh
    fi
fi

install_ncnn
if python_base_ready && display_ready; then
    exit 0
fi
if [ "${ROBOT_MONITOR_OFFLINE:-0}" = 1 ]; then
    printf 'オフラインセットアップに必要な .deb または wheel が不足しています。\n' >&2
    exit 1
fi
if python_base_ready; then
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends \
        tigervnc-standalone-server xinit xauth x11-xserver-utils
else
    ./setup-pi.sh --remote
fi
install_ncnn
python_base_ready && display_ready
