#!/bin/sh
set -eu
export YOLO_OFFLINE=true

session_dir="$HOME/.cache/robot-control-monitor/remote"
pid_file="$session_dir/xinit.pid"
socket="$session_dir/vnc.sock"
log_file="$session_dir/session.log"

hdmi_pid() {
    main=$(systemctl show robot-monitor.service -p MainPID --value 2>/dev/null) || return 1
    case "$main" in
        ''|0|*[!0-9]*) return 1 ;;
    esac
    printf '%s\n' "$main"
}

running_pid() {
    hdmi_pid || virtual_pid
}

virtual_pid() {
    IFS= read -r pid 2>/dev/null < "$pid_file" || return 1
    case "$pid" in
        ''|0|*[!0-9]*) return 1 ;;
    esac
    [ "$(cat "/proc/$pid/comm" 2>/dev/null || :)" = xinit ] &&
        tr '\000' '\n' 2>/dev/null < "/proc/$pid/cmdline" | grep -Fxq -- "$socket" || return 1
    printf '%s\n' "$pid"
}

usage() {
    printf 'Usage: %s [--start | --restart | --attach] [--camera INDEX]\n' "$0"
    printf '       %s --status | --state | --stop | --logs\n' "$0"
    printf 'Run without options in a terminal to open the menu.\n'
}

stop_session_now() {
    if hdmi_pid >/dev/null; then
        echo "HDMI表示中です。停止・再起動は sudo systemctl stop または restart robot-monitor.service を使ってください。" >&2
        return 1
    fi
    if ! pid=$(virtual_pid); then
        printf '仮想画面は停止中です。\n'
        return 0
    fi
    kill -TERM "$pid"
    printf 'Piの仮想画面を停止しています…\n'
    attempt=0
    while virtual_pid >/dev/null; do
        attempt=$((attempt + 1))
        if [ "$attempt" -ge 20 ]; then
            printf '停止に時間がかかっています (PID %s)。\n' "$pid" >&2
            return 1
        fi
        sleep .5
    done
    printf '停止しました。\n'
}

show_logs() {
    if hdmi_pid >/dev/null; then
        journalctl -b -u robot-monitor.service -n "${1:-40}" --no-pager
        return
    fi
    if [ -s "$log_file" ]; then
        tail -n "${1:-40}" "$log_file"
    else
        printf 'ログはまだありません。\n'
    fi
}

project_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
mode=--foreground
case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    --start|--background|--attach|--restart|--foreground) mode=$1; shift ;;
    --state)
        if [ "$#" -ne 1 ]; then usage >&2; exit 2; fi
        if pid=$(running_pid); then
            if [ -S "$socket" ]; then printf 'running %s\n' "$pid"; else printf 'starting %s\n' "$pid"; fi
        else
            printf 'stopped\n'
        fi
        exit 0
        ;;
    --status)
        if [ "$#" -ne 1 ]; then usage >&2; exit 2; fi
        if pid=$(running_pid); then
            if [ -S "$socket" ]; then
                printf '稼働中 (PID %s)\nVNCソケット: %s\n' "$pid" "$socket"
            else
                printf '起動中 (PID %s)\n' "$pid"
            fi
        else
            printf '仮想画面は停止中です。\n'
        fi
        exit 0
        ;;
    --stop)
        if [ "$#" -ne 1 ]; then usage >&2; exit 2; fi
        stop_session_now
        exit
        ;;
    --logs)
        if [ "$#" -ne 1 ]; then usage >&2; exit 2; fi
        show_logs 80
        exit 0
        ;;
    '')
        if [ -t 0 ] && [ -t 1 ]; then mode=--menu; fi
        ;;
esac
if [ "$#" -ne 0 ]; then
    if [ "$#" -ne 2 ] || [ "$1" != "--camera" ]; then
        usage >&2
        exit 2
    fi
    case "$2" in
        ''|*[!0-9]*) printf 'Camera index must be a non-negative integer.\n' >&2; exit 2 ;;
    esac
fi

if [ "$mode" = --menu ]; then
    . "$project_dir/tui.sh"
    trap 'tui_cooked' EXIT
    trap 'exit 130' INT HUP TERM
    on_console=false
    case "$(tty 2>/dev/null || :)" in /dev/tty[0-9]*) on_console=true ;; esac
    refresh() {
        state=stopped state_pid=
        if state_pid=$(running_pid); then
            if [ -S "$socket" ]; then state=running; else state=starting; fi
        fi
    }
    header() {
        printf '\n  %sRobot Control Monitor%s  %sRaspberry Pi%s\n' "$tui_bold" "$tui_reset" "$tui_dim" "$tui_reset"
        tui_rule
        tui_row '仮想画面' "$(tui_state_label "$state" "$state_pid")"
        tui_row 'ホスト  ' "$(hostname 2>/dev/null || :)"
        tui_row '接続方法' "操作PCで ./connect-pi-remote.sh"
    }
    while :; do
        refresh
        if [ "$state" = stopped ]; then
            set -- 'start|仮想画面を起動（バックグラウンド）'
        else
            set -- 'restart|仮想画面を再起動' 'stop|仮想画面を停止'
        fi
        set -- "$@" 'refresh|状態を更新' 'logs|ログを見る'
        if "$on_console" && [ "$state" = stopped ]; then
            set -- "$@" 'hdmi|この画面（HDMI）に全画面表示'
        fi
        tui_menu header "$@"
        case "$tui_choice" in
            quit) break ;;
            refresh) ;;
            start|restart)
                if "$project_dir/launch-pi-remote.sh" "--$tui_choice"; then
                    if [ "$tui_choice" = restart ]; then
                        tui_message=$(tui_ok '再起動しました。')
                    else
                        tui_message=$(tui_ok '起動しました。操作PCから接続できます。')
                    fi
                else
                    tui_pause
                fi
                ;;
            stop)
                if "$project_dir/launch-pi-remote.sh" --stop >/dev/null; then
                    tui_message=$(tui_ok '停止しました。')
                else
                    tui_message=$(tui_error '停止に失敗しました。')
                fi
                ;;
            logs)
                printf '  %s%s%s\n\n' "$tui_dim" "$log_file" "$tui_reset"
                show_logs 40
                tui_pause
                ;;
            hdmi)
                "$project_dir/launch-pi.sh" || tui_pause
                ;;
        esac
    done
    if [ "$state" != stopped ]; then
        printf '仮想画面はバックグラウンドで動き続けます。\n'
    fi
    exit 0
fi

umask 077
mkdir -p "$session_dir"
chmod 700 "$session_dir"
if [ "$mode" = --restart ]; then
    stop_session_now >/dev/null
    mode=--start
fi
if [ "$mode" != --foreground ]; then
    if ! running_pid >/dev/null; then
        printf '\n=== %s ===\n' "$(date '+%F %T')" >> "$log_file"
        nohup setsid "$project_dir/launch-pi-remote.sh" --foreground "$@" </dev/null >> "$log_file" 2>&1 &
    fi
    attempt=0
    while ! { [ -S "$socket" ] && running_pid >/dev/null; }; do
        attempt=$((attempt + 1))
        if [ "$attempt" -ge 20 ]; then
            printf '仮想画面を起動できませんでした。ログ: %s\n' "$log_file" >&2
            tail -n 15 "$log_file" >&2 || :
            exit 1
        fi
        sleep 1
    done
    printf 'モニターセッションは稼働中です。\n'
    if [ "$mode" = --attach ]; then
        pid=$(running_pid)
        while [ "$(running_pid || :)" = "$pid" ]; do sleep 1; done
    fi
    exit 0
fi

if [ ! -x "$project_dir/.venv/bin/python" ]; then
    printf 'Run the monitor setup before starting the remote screen.\n' >&2
    exit 1
fi
if ! server=$(command -v Xtigervnc); then
    printf 'Install tigervnc-standalone-server to start the remote screen.\n' >&2
    exit 1
fi
for command in xinit xauth mcookie flock xset; do
    if ! command -v "$command" >/dev/null; then
        printf 'Missing command: %s\n' "$command" >&2
        exit 1
    fi
done

exec 9>"$session_dir/lock"
if ! flock -n 9; then
    printf 'The monitor remote screen is already running.\n' >&2
    exit 1
fi

XAUTHORITY=$(mktemp "$session_dir/Xauthority.XXXXXX")
export XAUTHORITY
trap 'rm -f -- "$XAUTHORITY" "$socket" "$pid_file"' EXIT
xinit_pid=
stop_session() {
    if [ -n "$xinit_pid" ]; then
        kill -TERM "$xinit_pid" 2>/dev/null || :
        wait "$xinit_pid" || :
    fi
    exit 130
}
trap stop_session HUP INT TERM
rm -f -- "$socket"
display=:17
xauth -f "$XAUTHORITY" add "$display" MIT-MAGIC-COOKIE-1 "$(mcookie)"

printf 'Forward a local VNC port with SSH to this socket:\n  %s\n' "$socket"
# The monitor pauses its camera and AI while no VNC viewer is attached.
export ROBOT_MONITOR_VNC_SOCKET="$socket"
cd "$project_dir"
# No VNC TCP listener on the Pi. The socket is accessible to this user via SSH.
# The camera view changes every frame, so comparing framebuffers only costs CPU;
# FrameRate caps encoding at the monitor's own maximum redraw rate.
xinit "$project_dir/launch-pi.sh" --x-session "$@" -- "$server" "$display" \
    -geometry 800x480 -depth 24 -fp built-ins -nolisten tcp -auth "$XAUTHORITY" \
    -rfbport -1 -rfbunixpath "$socket" -rfbunixmode 0600 -SecurityTypes None \
    -AcceptSetDesktopSize=0 -SendCutText=0 -AcceptCutText=0 \
    -CompareFB=0 -FrameRate=24 &
xinit_pid=$!
printf '%s\n' "$xinit_pid" > "$pid_file"
wait "$xinit_pid"
