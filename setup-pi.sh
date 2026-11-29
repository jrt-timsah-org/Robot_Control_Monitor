#!/bin/sh
set -eu

remote=false
case "${1:-}" in
    -h|--help)
        printf 'Usage: %s [--remote]\nInstall the Robot Control Monitor on Raspberry Pi OS Lite (64-bit).\n' "$0"
        exit 0
        ;;
    --remote) remote=true; shift ;;
esac
if [ "$#" -ne 0 ]; then
    printf 'Usage: %s [--remote]\n' "$0" >&2
    exit 2
fi

if [ "$(id -u)" -eq 0 ]; then
    printf 'Run setup as your normal user. It uses sudo for apt only.\n' >&2
    exit 1
fi
if ! command -v dpkg >/dev/null || [ "$(dpkg --print-architecture)" != arm64 ]; then
    printf 'Setup requires Raspberry Pi OS Lite (64-bit, arm64).\n' >&2
    exit 1
fi

. /etc/os-release
case "${VERSION_CODENAME:-}" in
    bookworm) glib=libglib2.0-0 ;;
    trixie) glib=libglib2.0-0t64 ;;
    *)
        printf 'Setup supports Raspberry Pi OS Bookworm and Trixie.\n' >&2
        exit 1
        ;;
esac

project_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
cd "$project_dir"

printf '\nInstalling system packages...\n'
set -- xserver-xorg-core xserver-xorg-input-libinput xinit xauth \
    x11-xserver-utils fonts-dejavu-core python3-tk python3-venv "$glib"
if "$remote"; then
    set -- "$@" tigervnc-standalone-server
fi
sudo apt-get update
sudo apt-get install -y "$@"

printf '\nInstalling Python packages...\n'
if [ ! -x .venv/bin/python ]; then
    /usr/bin/python3 -m venv .venv
fi
python=.venv/bin/python
# Install CPU builds first so Ultralytics can reuse them.
"$python" -m pip install --only-binary=:all: --index-url https://download.pytorch.org/whl/cpu torch torchvision
"$python" -m pip install --only-binary=:all: -r requirements-pi.txt

printf '\nChecking the selected model and Python imports...\n'
model=$("$python" -c 'from app import resolve_model; print(resolve_model()[0].name)')
case "$model" in
    *_ncnn_model) "$python" -m pip install --only-binary=:all: ncnn ;;
    *.onnx) "$python" -m pip install --only-binary=:all: onnxruntime ;;
esac
"$python" -m pip check
PYGAME_HIDE_SUPPORT_PROMPT=1 "$python" -c 'import pygame, torch, torchvision, ultralytics'

printf '\nSetup complete. Run ./launch-pi.sh from the Pi local text console.\n'
