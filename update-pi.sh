#!/usr/bin/env bash
# Run on the development PC. Reuse connect-pi-remote.sh's SSH settings.
set -euo pipefail
cd -- "$(dirname -- "$0")"
config=${XDG_CONFIG_HOME:-$HOME/.config}/robot-control-monitor
target=admin@extimsah.local
port=22
if [[ -f $config/ssh-target ]]; then
    read -r target port < "$config/ssh-target"
fi
mode=apply
for arg in "$@"; do
    case "$arg" in
        --dry-run) mode=list ;;
        --check) mode=check ;;
        -h|--help)
            echo "使い方: ./update-pi.sh [--dry-run | --check] [user@host]"
            echo "  通常       差分をテストして更新し、稼働中のHDMIモニターを再起動"
            echo "  --dry-run  差分の一覧のみ"
            echo "  --check    Piの一時領域でテストのみ"
            exit 0 ;;
        -*) echo "不明なオプション: $arg" >&2; exit 2 ;;
        *) target=$arg ;;
    esac
done
[[ $target =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.:@-]*$ && $port =~ ^[0-9]+$ ]] ||
    { echo "SSH接続先またはポートが不正です" >&2; exit 2; }

files=(app.py detector.py test_pipeline.py README.md requirements-pi.txt
       configure-hdmi.sh hdmi-session.sh launch-pi.sh launch-pi-remote.sh
       prepare-pi-remote.sh setup-pi.sh setup-offline.sh tui.sh
       controller_diagnostics.py export_pi_model.py merge_damage_panel_coco.py
       models/robot_panel/{model.json,best.pt}
       models/robot_panel/best_ncnn_model/{metadata.yaml,model.ncnn.param,model.ncnn.bin})
tmp=$(mktemp -d /tmp/robot-update.XXXXXXXX)
ssh_cmd=(ssh -T -p "$port" -o ConnectTimeout=8 -o ServerAliveInterval=10 -S "$tmp/ssh")
if [[ -f $config/id_ed25519 ]]; then ssh_cmd+=(-i "$config/id_ed25519"); fi
cleanup() {
    "${ssh_cmd[@]}" -O exit -- "$target" >/dev/null 2>&1 || :
    rm -rf -- "$tmp"
}
trap cleanup EXIT
remote() { "${ssh_cmd[@]}" -o BatchMode=yes -- "$target" "$@"; }
if command -v sha256sum >/dev/null; then
    sha256sum "${files[@]}" > "$tmp/manifest"
else
    shasum -a 256 "${files[@]}" > "$tmp/manifest"
fi
echo "接続先: $target ($port)"
"${ssh_cmd[@]}" -MNf -- "$target"
# Paths come only from the fixed list above.
remote 'cd "$HOME/Robot_Control_Monitor" && test -x .venv/bin/python || exit 1
    sha256sum -- '"${files[*]}"' 2>/dev/null || :' > "$tmp/current"
changed=()
while read -r hash file; do
    if ! grep -Fqx "$hash  $file" "$tmp/current"; then
        changed+=("$file")
        echo "  更新: $file"
    fi
done < "$tmp/manifest"
if (( ${#changed[@]} == 0 )); then
    echo "差分なし。再起動は不要です。"
    [[ $mode == check ]] || exit 0
fi
[[ $mode != list ]] || exit 0

# The receiver runs under a lock. Unchanged files are copied on the Pi and the
# complete candidate must match the PC manifest before any live file is replaced.
cat > "$tmp/install.sh" <<'PI'
set -euo pipefail
stage=$PWD
live=$HOME/Robot_Control_Monitor
python=$live/.venv/bin/python
unit=robot-monitor.service
export DISPLAY=:0 PYTHONDONTWRITEBYTECODE=1 YOLO_OFFLINE=true
mapfile -t changed < changes
while read -r hash file; do
    if [[ ! -f $file ]]; then
        mkdir -p "$(dirname "$file")"
        cp -p "$live/$file" "$file"
    fi
done < manifest
sha256sum --check --quiet manifest
for f in ./*.sh; do
    [[ $f == ./install.sh ]] || sh -n "$f"
done
echo "Pi上でテスト中…"
"$python" -m unittest -v test_pipeline
[[ $1 == apply ]] || { echo "テスト完了。本体は変更していません。"; exit 0; }

main_pid() { systemctl show "$unit" -p MainPID --value; }
window() { xwininfo -name 'ROBOCON // PANEL MONITOR' 2>/dev/null | awk '/Window id:/ {print $4}'; }
# Ask Tk to close normally so it saves settings. The existing systemd unit
# restarts the dedicated X session without sudo or a device reboot.
close_window() {
    "$python" - "$1" <<'PY'
import ctypes as c
import sys
x = c.CDLL("libX11.so.6")
x.XOpenDisplay.restype = c.c_void_p
display = c.c_void_p(x.XOpenDisplay(None))
if not display.value:
    raise SystemExit("X display unavailable")
class ClientMessage(c.Structure):
    _fields_ = [("type", c.c_int), ("serial", c.c_ulong), ("send_event", c.c_int),
                ("display", c.c_void_p), ("window", c.c_ulong), ("message_type", c.c_ulong),
                ("format", c.c_int), ("data", c.c_long * 5)]
event = (c.c_long * 24)()
msg = ClientMessage.from_buffer(event)
msg.type, msg.display, msg.window = 33, display, int(sys.argv[1], 16)
msg.message_type = x.XInternAtom(display, b"WM_PROTOCOLS", 0)
msg.format = 32
msg.data[0] = x.XInternAtom(display, b"WM_DELETE_WINDOW", 0)
if not x.XSendEvent(display, msg.window, 0, 0, c.byref(event)):
    raise SystemExit("WM_DELETE_WINDOW failed")
x.XSync(display, 0)
PY
}
restart=false
for file in "${changed[@]}"; do
    case "$file" in
        app.py|detector.py|models/*|hdmi-session.sh|configure-hdmi.sh|launch-pi.sh) restart=true ;;
    esac
done
old=$(main_pid)
if [[ $old == 0 ]]; then
    restart=false
elif "$restart"; then
    [[ $(systemctl show "$unit" -p Restart --value) == always ]] ||
        { echo "自動再起動が無効です。更新を中止します。" >&2; exit 1; }
    win=$(window)
    [[ -n $win ]] || { echo "HDMI画面を確認できません。" >&2; exit 1; }
fi

mkdir -p "$HOME/Archive"
backup=$(mktemp -d "$HOME/Archive/monitor-$(date +%Y%m%d-%H%M%S).XXXXXX")
echo "更新前の保存先: $backup"
for file in "${changed[@]}"; do
    if [[ -f $live/$file ]]; then
        mkdir -p "$backup/$(dirname "$file")"
        cp -p "$live/$file" "$backup/$file"
    fi
done
rollback() {
    echo "更新に失敗したため、元のファイルに戻します。" >&2
    for file in "${changed[@]}"; do
        if [[ -f $backup/$file ]]; then
            cp -p "$backup/$file" "$live/$file"
        else
            rm -f -- "$live/$file"
        fi
    done
}
trap rollback EXIT
for file in "${changed[@]}"; do
    mkdir -p "$live/$(dirname "$file")"
    case "$file" in *.sh) chmod u+x "$file" ;; esac
    mv -f "$file" "$live/$file"
done
(cd "$live" && sha256sum --check --quiet "$stage/manifest")
if "$restart"; then
    echo "モニターを再起動中…"
    close_window "$win"
    ready=false
    for ((i=0; i<40; i++)); do
        sleep 1
        pid=$(main_pid)
        if [[ $pid != 0 && $pid != "$old" && -S $HOME/.cache/robot-control-monitor/remote/vnc.sock ]] &&
           window >/dev/null; then
            sleep 2
            if [[ $(main_pid) == "$pid" ]] && window >/dev/null; then ready=true; break; fi
        fi
    done
    "$ready" || { echo "再起動を確認できませんでした。" >&2; exit 1; }
    echo "HDMI画面とVNCソケットの復帰を確認しました。"
elif [[ $old == 0 ]]; then
    echo "HDMIサービスは停止中です。次回起動時に反映されます。"
fi
trap - EXIT
echo "更新完了"
PI
touch "$tmp/changes"
if (( ${#changed[@]} )); then
    printf '%s\n' "${changed[@]}" > "$tmp/changes"
fi
# Keep the package local until tar succeeds. A broken transfer cannot run install.sh.
COPYFILE_DISABLE=1 tar -cf "$tmp/upload.tar" "${changed[@]}" -C "$tmp" manifest changes install.sh
remote 'set -eu
    cd "$HOME/Robot_Control_Monitor"
    exec 9<.
    flock -n 9 || { echo "別の更新が実行中です。" >&2; exit 1; }
    stage=$(mktemp -d "$PWD/.update.XXXXXXXX")
    trap '\''rm -rf -- "$stage"'\'' EXIT
    cd "$stage"
    tar -xf -
    bash install.sh '"$mode" < "$tmp/upload.tar"
