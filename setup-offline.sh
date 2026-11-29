#!/bin/sh
set -eu
export YOLO_OFFLINE=true

if [ "$(id -u)" -eq 0 ]; then
    printf 'Run as your normal Pi user. The script uses sudo for system packages.\n' >&2
    exit 1
fi

project_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
cd "$project_dir"
set -- "$project_dir"/offline/debs/*.deb
if [ ! -f "$1" ] || [ ! -d offline/wheels ]; then
    printf 'The offline bundle must contain offline/debs and offline/wheels.\n' >&2
    exit 1
fi

printf '\nInstalling system packages from the SD card...\n'
sudo dpkg -i "$@"

printf '\nInstalling Python packages from the SD card...\n'
/usr/bin/python3 -m venv .venv
python=.venv/bin/python
"$python" -m pip --disable-pip-version-check install --no-index --only-binary=:all: \
    --find-links "$project_dir/offline/wheels" -r requirements-pi.txt \
    "$project_dir"/offline/wheels/torch-*.whl "$project_dir"/offline/wheels/torchvision-*.whl
# The bundled NCNN model runs cooler with ncnn; without its wheel the app uses PyTorch.
if ! "$python" -m pip --disable-pip-version-check install --no-index --only-binary=:all: \
    --find-links "$project_dir/offline/wheels" ncnn; then
    printf 'No ncnn wheel in offline/wheels. The monitor will use PyTorch (more CPU and heat).\n' >&2
fi
"$python" -m pip --disable-pip-version-check check
"$python" -c 'import app, torch, torchvision; from ultralytics import YOLO; YOLO(str(app.resolve_model()[0]))'
printf '\nSetup complete. Use ./launch-pi.sh from the Pi local text console.\n'
