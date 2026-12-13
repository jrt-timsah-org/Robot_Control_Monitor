#!/bin/sh
set -eu

project_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
python="$project_dir/.venv/bin/python"

# startx runs this branch after the dedicated X server is ready.
if [ "${1:-}" = "--x-session" ]; then
    shift
    if [ "${ROBOT_MONITOR_HDMI_CONFIGURED:-}" != 1 ]; then
        "$project_dir/configure-hdmi.sh"
    fi
    xset s off
    xset -dpms 2>/dev/null || :
    exec "$python" "$project_dir/app.py" --profile pi --kiosk "$@"
fi

usage() {
    printf 'Usage: %s [--camera INDEX]\n' "$0"
}

case "${1:-}" in
    -h|--help)
        usage
        exit 0
        ;;
    --camera)
        if [ "$#" -ne 2 ]; then
            usage >&2
            exit 2
        fi
        case "$2" in
            ''|*[!0-9]*)
                usage >&2
                exit 2
                ;;
        esac
        ;;
    '')
        if [ "$#" -ne 0 ]; then
            usage >&2
            exit 2
        fi
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac

case "$(tty 2>/dev/null || :)" in
    /dev/tty[0-9]*) ;;
    *)
        printf 'Run this on the Pi local text console (tty1, tty2, etc.). For SSH, use ./launch-pi-remote.sh.\n' >&2
        exit 1
        ;;
esac

if ! command -v startx >/dev/null || ! command -v xset >/dev/null || [ ! -x "$python" ]; then
    printf 'Run ./setup-pi.sh before launching.\n' >&2
    exit 1
fi

cd "$project_dir"
exec startx "$project_dir/launch-pi.sh" --x-session "$@" -- -nolisten tcp
