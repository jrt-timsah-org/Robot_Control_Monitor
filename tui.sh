# Small POSIX-sh terminal menu shared by connect-pi-remote.sh and launch-pi-remote.sh.
# Source this file; it only defines functions and variables.

tui_esc=$(printf '\033')
tui_saved_stty=
tui_message=
tui_choice=

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-dumb}" != dumb ]; then
    tui_bold="${tui_esc}[1m" tui_dim="${tui_esc}[2m" tui_rev="${tui_esc}[7m"
    tui_red="${tui_esc}[31m" tui_green="${tui_esc}[32m" tui_yellow="${tui_esc}[33m"
    tui_cyan="${tui_esc}[36m" tui_reset="${tui_esc}[0m"
else
    tui_bold= tui_dim= tui_rev= tui_red= tui_green= tui_yellow= tui_cyan= tui_reset=
fi

tui_available() {
    [ -t 0 ] && [ -t 1 ] && [ "${TERM:-dumb}" != dumb ]
}

tui_raw() {
    if [ -z "$tui_saved_stty" ]; then tui_saved_stty=$(stty -g); fi
    stty -icanon -echo min 1 time 0
    printf '%s[?25l' "$tui_esc"
    tui_cursor_hidden=true
}

tui_cooked() {
    if [ -n "$tui_saved_stty" ]; then
        stty "$tui_saved_stty" 2>/dev/null || :
        tui_saved_stty=
    fi
    if [ -n "${tui_cursor_hidden:-}" ]; then
        printf '%s[?25h' "$tui_esc"
        tui_cursor_hidden=
    fi
}

tui_clear() {
    printf '%s[H%s[2J' "$tui_esc" "$tui_esc"
}

tui_rule() {
    printf '  %s────────────────────────────────────────────────%s\n' "$tui_dim" "$tui_reset"
}

# tui_row LABEL VALUE (LABEL is padded by the caller to 8 columns)
tui_row() {
    printf '  %s%s%s  %s\n' "$tui_dim" "$1" "$tui_reset" "$2"
}

# Sets tui_key to: up, down, enter, esc, a single character, or other.
tui_read_key() {
    tui_key=$(dd bs=1 count=1 2>/dev/null) || tui_key=
    case "$tui_key" in
        '') tui_key=enter; return ;;
        "$tui_esc") ;;
        *) return ;;
    esac
    stty min 0 time 1
    tui_rest=$(dd bs=4 count=1 2>/dev/null) || tui_rest=
    stty min 1 time 0
    case "$tui_rest" in
        '[A'|'OA') tui_key=up ;;
        '[B'|'OB') tui_key=down ;;
        '') tui_key=esc ;;
        *) tui_key=other ;;
    esac
}

# tui_menu HEADER_FUNCTION "action|label" ...
# Sets tui_choice to the chosen action, or to "quit".
tui_menu() {
    tui_h=$1
    shift
    tui_n=$#
    tui_sel=${tui_selected:-1}
    if [ "$tui_sel" -gt "$tui_n" ]; then tui_sel=1; fi
    tui_raw
    while :; do
        tui_clear
        "$tui_h"
        tui_rule
        tui_i=0
        for tui_item in "$@"; do
            tui_i=$((tui_i + 1))
            tui_label=${tui_item#*|}
            if [ "$tui_i" -eq "$tui_sel" ]; then
                printf '  %s%s ▸ %d  %s %s\n' "$tui_rev" "$tui_bold" "$tui_i" "$tui_label" "$tui_reset"
            else
                printf '     %s%d%s  %s\n' "$tui_cyan" "$tui_i" "$tui_reset" "$tui_label"
            fi
        done
        printf '     %sq%s  終了\n' "$tui_cyan" "$tui_reset"
        tui_rule
        printf '  %s↑↓ 選択   Enter 決定   数字 直接実行   q 終了%s\n' "$tui_dim" "$tui_reset"
        if [ -n "$tui_message" ]; then printf '\n  %s\n' "$tui_message"; fi
        tui_read_key
        case "$tui_key" in
            up|k) tui_sel=$((tui_sel > 1 ? tui_sel - 1 : tui_n)) ;;
            down|j) tui_sel=$((tui_sel < tui_n ? tui_sel + 1 : 1)) ;;
            enter) break ;;
            q|Q|esc) tui_choice=quit; tui_cooked; tui_clear; return ;;
            [1-9])
                if [ "$tui_key" -le "$tui_n" ]; then tui_sel=$tui_key; break; fi
                ;;
        esac
    done
    tui_selected=$tui_sel
    eval "tui_item=\${$tui_sel}"
    tui_choice=${tui_item%%|*}
    tui_message=
    tui_cooked
    tui_clear
}

tui_pause() {
    printf '\n  %sEnterでメニューに戻ります%s' "$tui_dim" "$tui_reset"
    tui_raw
    while :; do
        tui_read_key
        case "$tui_key" in enter|q|Q|esc|' ') break ;; esac
    done
    tui_cooked
}

# tui_confirm QUESTION -> success when the user answers y.
tui_confirm() {
    printf '  %s [y/N] ' "$1"
    tui_raw
    tui_read_key
    tui_cooked
    case "$tui_key" in
        y|Y) printf 'y\n'; return 0 ;;
        *) printf 'n\n'; return 1 ;;
    esac
}

tui_ok() { printf '%s✓%s %s' "$tui_green" "$tui_reset" "$1"; }
tui_warn() { printf '%s!%s %s' "$tui_yellow" "$tui_reset" "$1"; }
tui_error() { printf '%s✗%s %s' "$tui_red" "$tui_reset" "$1"; }

# tui_state_label STATE [PID] -> colored, human readable Pi screen state.
tui_state_label() {
    case "$1" in
        running) printf '%s● 稼働中%s  %sPID %s%s' "$tui_green" "$tui_reset" "$tui_dim" "$2" "$tui_reset" ;;
        starting) printf '%s● 起動中%s' "$tui_yellow" "$tui_reset" ;;
        stopped) printf '%s○ 停止中%s' "$tui_dim" "$tui_reset" ;;
        unsetup) printf '%s○ 未セットアップ%s' "$tui_yellow" "$tui_reset" ;;
        offline) printf '%s✗ 接続できません%s' "$tui_red" "$tui_reset" ;;
        unsupported) printf '%s✗ Raspberry Pi OS 64-bit ではありません%s' "$tui_red" "$tui_reset" ;;
        *) printf '%s? 不明%s' "$tui_dim" "$tui_reset" ;;
    esac
}
