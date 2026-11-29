#!/bin/sh
set -eu

usage() {
    cat <<EOF
Usage: $0 [OPTIONS] [[USER@]HOST]

端末から引数なしで実行するとメニューを開きます。初回は接続先とパスワードを聞き、
このPC専用のSSH鍵をPiに登録します。次回からはパスワードなしで接続します。

  --connect        メニューを出さずに起動・接続し、Ctrl+C まで転送を続ける
  --status         Pi側の仮想画面の状態を表示
  --stop           Pi側の仮想画面を停止
  --logs           Pi側のログを表示
  --configure      接続先とパスワードを設定し直す
  --offline        Piでのパッケージのダウンロードを禁止
  --no-viewer      VNCビューアを自動で開かない
  --ssh-port PORT  SSHポート（既定 22）
EOF
}

offline=0
viewer=true
ssh_port=
target=
action=
configure=false
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --offline) offline=1 ;;
        --no-viewer) viewer=false ;;
        --configure) configure=true ;;
        --connect|--status|--stop|--logs)
            if [ -n "$action" ]; then usage >&2; exit 2; fi
            action=$1
            ;;
        --ssh-port)
            shift
            ssh_port="${1:-}"
            case "$ssh_port" in ''|*[!0-9]*) usage >&2; exit 2 ;; esac
            if [ "$ssh_port" -lt 1 ] || [ "$ssh_port" -gt 65535 ]; then usage >&2; exit 2; fi
            ;;
        ''|-*) usage >&2; exit 2 ;;
        *)
            if [ -n "$target" ]; then usage >&2; exit 2; fi
            target=$1
            ;;
    esac
    shift
done

for executable in ssh ssh-keygen tar; do
    if ! command -v "$executable" >/dev/null; then
        printf 'このPCに %s が必要です。\n' "$executable" >&2
        exit 1
    fi
done

# Keep macOS tar from adding resource-fork entries that GNU tar warns about.
export COPYFILE_DISABLE=1
project_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
cd "$project_dir"
. "$project_dir/tui.sh"
helpers='prepare-pi-remote.sh setup-offline.sh setup-pi.sh launch-pi-remote.sh launch-pi.sh tui.sh'
# Sent whenever the copy on the Pi differs, so app and model updates reach the Pi.
app_files='app.py detector.py requirements-pi.txt models/robot_panel/model.json models/robot_panel/best.pt
    models/robot_panel/best_ncnn_model/model.ncnn.param models/robot_panel/best_ncnn_model/model.ncnn.bin
    models/robot_panel/best_ncnn_model/metadata.yaml'
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/robot-control-monitor"
config="$config_dir/ssh-target"
key="$config_dir/id_ed25519"
platform=$(uname -s)

interactive=false
if tui_available; then interactive=true; fi
if [ -z "$action" ] && ! "$interactive"; then action=--connect; fi

# ---------------------------------------------------------------- settings

valid_target() {
    case "$1" in
        -*|*[!a-zA-Z0-9._:@-]*|@*|*@|*@*@*|'') return 1 ;;
    esac
}

save_config() {
    (
        umask 077
        mkdir -p "$config_dir"
        temporary=$(mktemp "$config_dir/ssh-target.XXXXXX")
        trap 'rm -f -- "$temporary"' EXIT
        printf '%s %s\n' "$target" "$ssh_port" > "$temporary"
        mv -f -- "$temporary" "$config"
    )
}

ask_target() {
    default_target=${target:-admin@extimsah.local}
    default_port=${ssh_port:-22}
    tui_clear
    printf '\n  %s接続先の設定%s\n' "$tui_bold" "$tui_reset"
    tui_rule
    printf '  Piの %suser@hostname%s を入力してください。IPアドレスも使えます。\n\n' "$tui_bold" "$tui_reset"
    hosts=
    if command -v avahi-browse >/dev/null; then
        printf '  %s同じネットワークのSSH機器を探しています…%s\r' "$tui_dim" "$tui_reset"
        hosts=$(avahi-browse -lrtpk _ssh._tcp 2>/dev/null | awk -F';' '
            $1 == "=" && $7 == "local" && $8 ~ /^[[:alnum:]][[:alnum:].-]*[.]local$/ && $10 ~ /^[0-9]+$/ {
                if (!seen[$8 ":" $10]++) print $8, $10
            }' | sort) || hosts=
        printf '%s[K' "$tui_esc"
        if [ -n "$hosts" ]; then
            printf '  見つかった機器（番号でも選べます）:\n'
            printf '%s\n' "$hosts" | awk '{printf "    %d  %s (ポート %s)\n", NR, $1, $2}'
            printf '\n'
        fi
    fi
    while :; do
        printf '  接続先 [%s]> ' "$default_target"
        IFS= read -r answer || exit 1
        port_hint=
        case "$answer" in
            '') answer=$default_target; port_hint=$default_port ;;
            *[!0-9]*) ;;
            *)
                found=$(printf '%s\n' "$hosts" | awk -v n="$answer" 'NR == n && NF == 2 {print}')
                if [ -z "$found" ]; then printf '  %s\n' "$(tui_error '一覧にない番号です。')"; continue; fi
                user=${default_target%@*}
                case "$default_target" in *@*) ;; *) user=admin ;; esac
                answer="$user@${found% *}"
                port_hint=${found##* }
                ;;
        esac
        case "$answer" in *@*) ;; *) answer="admin@$answer" ;; esac
        if valid_target "$answer"; then break; fi
        printf '  %s\n' "$(tui_error 'user@hostname の形式で入力してください。')"
    done
    target=$answer
    while :; do
        printf '  SSHポート [%s]> ' "${port_hint:-$default_port}"
        IFS= read -r answer || exit 1
        answer=${answer:-${port_hint:-$default_port}}
        case "$answer" in
            *[!0-9]*) ;;
            *) if [ "$answer" -ge 1 ] && [ "$answer" -le 65535 ]; then break; fi ;;
        esac
        printf '  %s\n' "$(tui_error '1〜65535 の番号を入力してください。')"
    done
    ssh_port=$answer
    save_config
    login_ready=false
}

saved_target=
saved_port=
if [ -r "$config" ]; then
    IFS=' ' read -r saved_target saved_port < "$config" || :
fi
if [ -n "$target" ]; then
    case "$target" in *@*) ;; *) target="admin@$target" ;; esac
    if ! valid_target "$target"; then printf 'SSH接続先の形式が正しくありません。\n' >&2; exit 2; fi
    if [ "$target" = "$saved_target" ]; then ssh_port=${ssh_port:-$saved_port}; fi
elif [ -n "$saved_target" ]; then
    target=$saved_target
    ssh_port=${ssh_port:-$saved_port}
fi
if [ -z "$target" ] || "$configure"; then
    if ! "$interactive"; then
        printf '接続先が未設定です。端末で %s を実行するか、user@hostname を指定してください。\n' "$0" >&2
        exit 2
    fi
    ask_target
fi
ssh_port=${ssh_port:-22}

# ---------------------------------------------------------------- SSH

if [ ! -f "$key" ]; then
    (umask 077 && mkdir -p "$config_dir")
    ssh-keygen -q -t ed25519 -N '' -C "robot-control-monitor@$(hostname 2>/dev/null || echo client)" -f "$key"
fi

control_dir=$(mktemp -d /tmp/robot-monitor-ssh.XXXXXX)
control="$control_dir/ssh"
login_ready=false
remote_home=
forward_port=
forward_spec=
pi_state=unknown
pi_pid=
key_login=false

ssh_base() {
    ssh -p "$ssh_port" -i "$key" -o ConnectTimeout=8 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 "$@"
}

ssh_session() {
    ssh -p "$ssh_port" -S "$control" -o ControlMaster=no -o BatchMode=yes "$@"
}

master_alive() {
    ssh_session -O check -- "$target" >/dev/null 2>&1
}

close_master() {
    ssh_session -O exit -- "$target" >/dev/null 2>&1 || :
    rm -f -- "$control"
    forward_port= forward_spec= login_ready=false
}

cleanup() {
    close_master
    rm -f -- "$control_dir/error"
    rmdir -- "$control_dir" 2>/dev/null || :
    tui_cooked
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 1' HUP TERM

open_master() {
    ssh_base -S "$control" -o ControlMaster=yes -o ControlPersist=no "$@" -Nf -- "$target" 2> "$control_dir/error"
}

install_key() {
    printf '\n  %s にパスワードで一度ログインし、\n' "$target"
    printf '  このPC専用のSSH鍵を登録します。次回からはパスワードなしで接続します。\n\n'
    ssh_base -o StrictHostKeyChecking=accept-new -- "$target" '
        umask 077
        mkdir -p "$HOME/.ssh"
        key=$(cat)
        touch "$HOME/.ssh/authorized_keys"
        grep -qxF -- "$key" "$HOME/.ssh/authorized_keys" ||
            printf "%s\n" "$key" >> "$HOME/.ssh/authorized_keys"' < "$key.pub"
}

last_error() {
    sed -n '/./h; ${x;p;}' "$control_dir/error" 2>/dev/null | tr -d '\r' | cut -c1-90
}

# Connects the shared SSH session, registering the key on first use.
connect() {
    if master_alive; then return 0; fi
    close_master
    if open_master -o BatchMode=yes; then
        key_login=true
    else
        if grep -qiE 'resolve|timed out|refused|unreachable|no route' "$control_dir/error" 2>/dev/null ||
           ! "$interactive"; then
            pi_state=offline
            if "$interactive"; then
                tui_message=$(tui_error "接続できません: $(last_error)")
            else
                cat "$control_dir/error" >&2
            fi
            return 1
        fi
        tui_cooked
        if ! install_key; then
            pi_state=offline
            tui_message=$(tui_error 'ログインできませんでした。パスワードか接続先を確認してください。')
            return 1
        fi
        key_login=false
        if open_master -o BatchMode=yes; then
            key_login=true
        elif ! open_master; then
            pi_state=offline
            tui_message=$(tui_error "接続できません: $(last_error)")
            return 1
        fi
        if "$key_login"; then
            tui_message=$(tui_ok '鍵を登録しました。次回からパスワードなしで接続します。')
        else
            tui_message=$(tui_warn 'Piが鍵ログインを受け付けないため、毎回パスワードを使います。')
        fi
    fi
    login_ready=true
    probe
}

file_hashes() {
    if command -v sha256sum >/dev/null; then sha256sum -- "$@"; else shasum -a 256 -- "$@"; fi
}

# Checks the Pi, records its home directory, and sends helpers plus changed app files.
probe() {
    # shellcheck disable=SC2086
    present=$(for file in $app_files; do if [ -f "$file" ]; then printf '%s\n' "$file"; fi; done)
    info=$(ssh_session -T -- "$target" '
        if [ ! -r /etc/rpi-issue ] || [ "$(dpkg --print-architecture 2>/dev/null)" != arm64 ]; then
            printf "ROBOT_UNSUPPORTED=1\n"
            exit 0
        fi
        mkdir -p "$HOME/Robot_Control_Monitor"
        printf "ROBOT_HOME=%s\n" "$HOME"
        cd "$HOME/Robot_Control_Monitor"
        sha256sum -- '"$(printf '%s ' $present)"' 2>/dev/null | sed "s/^/ROBOT_SUM /"
        :') || { pi_state=offline; return 1; }
    if printf '%s\n' "$info" | grep -qx 'ROBOT_UNSUPPORTED=1'; then
        pi_state=unsupported
        return 1
    fi
    remote_home=$(printf '%s\n' "$info" | sed -n 's/^ROBOT_HOME=//p')
    case "$remote_home" in
        /*) ;;
        *) pi_state=offline; return 1 ;;
    esac
    remote_sums=$(printf '%s\n' "$info" | sed -n 's/^ROBOT_SUM //p')
    # shellcheck disable=SC2086
    changed=$(file_hashes $present | while read -r sum path; do
        printf '%s\n' "$remote_sums" | grep -qxF "$sum  $path" || printf '%s\n' "$path"
    done)
    if [ -n "$changed" ]; then
        printf '  Piにアプリを転送しています（%s ファイル）…\n' "$(printf '%s\n' "$changed" | wc -l | tr -d ' ')"
    fi
    # shellcheck disable=SC2086
    tar -cf - $helpers $changed | ssh_session -T -- "$target" 'tar -xf - -C "$HOME/Robot_Control_Monitor"'
    refresh_state
    if [ -n "$changed" ] && { [ "$pi_state" = running ] || [ "$pi_state" = starting ]; }; then
        tui_message=$(tui_warn 'アプリを更新しました。Pi側を再起動すると反映されます。')
    elif [ -n "$changed" ] && [ -z "$tui_message" ]; then
        tui_message=$(tui_ok 'Piのアプリを最新にしました。')
    fi
}

remote() {
    ssh_session "$@"
}

refresh_state() {
    if ! master_alive; then
        pi_state=offline pi_pid= forward_port= forward_spec=
        return 1
    fi
    case "$pi_state" in unsupported) return 1 ;; esac
    state=$(remote -T -- "$target" 'cd "$HOME/Robot_Control_Monitor" && ./launch-pi-remote.sh --state' 2>/dev/null) || state=
    pi_pid=
    case "$state" in
        'running '*) pi_state=running pi_pid=${state#running } ;;
        'starting '*) pi_state=starting pi_pid=${state#starting } ;;
        stopped) pi_state=stopped ;;
        *) pi_state=unknown ;;
    esac
}

prepare_pi() {
    printf 'Piの準備を確認しています…\n'
    remote -t -- "$target" "cd ~/Robot_Control_Monitor && ROBOT_MONITOR_OFFLINE=$offline ./prepare-pi-remote.sh" &&
        remote -T -- "$target" 'cd ~/Robot_Control_Monitor && ./launch-pi-remote.sh --start'
}

add_forward() {
    if [ -n "$forward_port" ]; then return 0; fi
    socket="$remote_home/.cache/robot-control-monitor/remote/vnc.sock"
    port=5901
    while [ "$port" -le 5910 ]; do
        spec="127.0.0.1:$port:$socket"
        if remote -O forward -o ExitOnForwardFailure=yes -L "$spec" -- "$target" 2>/dev/null; then
            forward_port=$port forward_spec=$spec
            return 0
        fi
        port=$((port + 1))
    done
    return 1
}

# Viewers must ask for Tight + JPEG. Remmina's default "Best" quality asks for Hextile,
# which sends ~0.75 MB per frame of camera video and stalls over Wi-Fi.
tigervnc_options='-AutoSelect=0 -PreferredEncoding=Tight -FullColor=1 -QualityLevel=7'

remmina_profile() {
    profile="$config_dir/monitor.remmina"
    (umask 077 && mkdir -p "$config_dir")
    cat > "$profile" <<EOF
[remmina]
name=Robot Control Monitor
protocol=VNC
server=127.0.0.1:$forward_port
quality=2
colordepth=32
viewonly=0
EOF
    printf '%s\n' "$profile"
}

open_viewer() {
    address="127.0.0.1:$forward_port"
    if ! "$viewer"; then
        viewer_message="VNCビューアで $address を開いてください。"
        return 0
    fi
    mac_tigervnc=$(ls -d /Applications/TigerVNC*.app 2>/dev/null | head -n 1) || mac_tigervnc=
    if [ "$platform" = Darwin ] && command -v vncviewer >/dev/null; then
        # shellcheck disable=SC2086
        nohup vncviewer $tigervnc_options "127.0.0.1::$forward_port" >/dev/null 2>&1 &
    elif [ "$platform" = Darwin ] && [ -n "$mac_tigervnc" ]; then
        # shellcheck disable=SC2086
        open -n -a "$mac_tigervnc" --args $tigervnc_options "127.0.0.1::$forward_port" >/dev/null 2>&1 &
    elif [ "$platform" = Darwin ]; then
        open "vnc://$address" >/dev/null 2>&1 &
        viewer_message="画面共有を開きました ($address)。動きが重い場合は TigerVNC Viewer を入れてください。"
        return 0
    elif [ -z "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
        viewer_message="VNCビューアで $address を開いてください（Tight / JPEG 推奨）。"
        return 0
    elif command -v remmina >/dev/null; then
        nohup remmina -c "$(remmina_profile)" >/dev/null 2>&1 &
    elif command -v vncviewer >/dev/null; then
        # shellcheck disable=SC2086
        nohup vncviewer $tigervnc_options "127.0.0.1::$forward_port" >/dev/null 2>&1 &
    else
        viewer_message="VNCビューア（Remmina や TigerVNC Viewer）で $address を開いてください（Tight / JPEG 推奨）。"
        return 0
    fi
    viewer_message="ビューアを開きました ($address)。"
}

# Prepares and starts the Pi screen when needed, then forwards and opens it.
start_and_view() {
    if [ "$pi_state" != running ]; then
        printf '\n'
        if ! prepare_pi; then
            printf '\n%s\n' "$(tui_error '起動できませんでした。上のメッセージを確認してください。')"
            "$interactive" && tui_pause
            refresh_state || :
            return 1
        fi
    fi
    if ! add_forward; then
        tui_message=$(tui_error 'SSH転送を開始できません。ポート5901〜5910を確認してください。')
        printf '%s\n' "$tui_message" >&2
        return 1
    fi
    refresh_state || :
    open_viewer
    tui_message=$(tui_ok "$viewer_message")
}

# ---------------------------------------------------------------- one-shot commands

fail_connect() {
    case "$pi_state" in
        unsupported) printf '接続先には Raspberry Pi OS 64-bit が必要です。\n' >&2 ;;
        *) if [ -n "$tui_message" ]; then printf '%s\n' "$tui_message" >&2; fi ;;
    esac
    exit 1
}

case "$action" in
    --status|--stop|--logs)
        connect || fail_connect
        remote -T -- "$target" "cd ~/Robot_Control_Monitor && exec ./launch-pi-remote.sh $action"
        exit
        ;;
    --connect)
        connect || fail_connect
        start_and_view
        printf '%s\n' "$viewer_message"
        printf 'VNC接続先は 127.0.0.1:%s です。Ctrl+C で転送を終了します（Piの画面は動き続けます）。\n' "$forward_port"
        remote -T -- "$target" 'cd ~/Robot_Control_Monitor && exec ./launch-pi-remote.sh --attach'
        exit
        ;;
esac

# ---------------------------------------------------------------- menu

header() {
    printf '\n  %sRobot Control Monitor%s  %sリモート操作%s\n' "$tui_bold" "$tui_reset" "$tui_dim" "$tui_reset"
    tui_rule
    if [ "$ssh_port" = 22 ]; then tui_row '接続先  ' "$target"; else tui_row '接続先  ' "$target (ポート $ssh_port)"; fi
    if ! "$login_ready"; then
        tui_row 'ログイン' "${tui_dim}未接続${tui_reset}"
    elif "$key_login"; then
        tui_row 'ログイン' "$(tui_ok '自動（SSH鍵）')"
    else
        tui_row 'ログイン' "$(tui_warn 'パスワード')"
    fi
    tui_row 'Piの画面' "$(tui_state_label "$pi_state" "$pi_pid")"
    if [ -n "$forward_port" ]; then
        tui_row '画面転送' "${tui_green}127.0.0.1:$forward_port${tui_reset} ${tui_dim}(このメニューを開いている間)${tui_reset}"
    fi
    if [ "$offline" = 1 ]; then
        tui_row '準備    ' "オフライン ${tui_dim}(Piでダウンロードしない)${tui_reset}"
    fi
}

tui_clear
printf '\n  %s に接続しています…\n' "$target"
connect || :
while :; do
    if [ "$pi_state" = offline ] || ! "$login_ready"; then
        set -- 'connect|再接続'
    elif [ "$pi_state" = unsupported ]; then
        set --
    elif [ "$pi_state" = running ] && [ -n "$forward_port" ]; then
        set -- 'view|画面を開く（VNCビューア）'
    elif [ "$pi_state" = running ]; then
        set -- 'view|画面に接続'
    else
        set -- 'view|起動して画面を開く'
    fi
    if "$login_ready" && [ "$pi_state" != unsupported ]; then
        if [ "$pi_state" = running ] || [ "$pi_state" = starting ]; then
            set -- "$@" 'restart|Pi側を再起動' 'stop|Pi側を停止'
        fi
        set -- "$@" 'refresh|状態を更新' 'logs|Piのログを見る'
    fi
    if [ "$offline" = 1 ]; then
        set -- "$@" 'offline|Piでのダウンロード: 禁止 → 許可にする'
    else
        set -- "$@" 'offline|Piでのダウンロード: 許可 → 禁止にする'
    fi
    set -- "$@" 'target|接続先を変更'
    tui_menu header "$@"
    case "$tui_choice" in
        quit) break ;;
        connect)
            printf '\n  %s に接続しています…\n' "$target"
            connect || :
            ;;
        view)
            if [ -n "$forward_port" ] && [ "$pi_state" = running ]; then
                open_viewer
                tui_message=$(tui_ok "$viewer_message")
            else
                start_and_view || :
            fi
            ;;
        refresh)
            if refresh_state; then tui_message=$(tui_ok '状態を更新しました。'); fi
            ;;
        restart|stop)
            printf '\n'
            if remote -T -- "$target" "cd ~/Robot_Control_Monitor && ./launch-pi-remote.sh --$tui_choice"; then
                if [ "$tui_choice" = stop ]; then tui_message=$(tui_ok 'Pi側の画面を停止しました。')
                else tui_message=$(tui_ok 'Pi側の画面を再起動しました。'); fi
            else
                tui_pause
            fi
            refresh_state || :
            ;;
        logs)
            printf '  %sPiのログ（最新40行）%s\n\n' "$tui_bold" "$tui_reset"
            remote -T -- "$target" 'tail -n 40 "$HOME/.cache/robot-control-monitor/remote/session.log" 2>/dev/null ||
                printf "ログはまだありません。\n"' || :
            tui_pause
            ;;
        offline)
            offline=$((1 - offline))
            ;;
        target)
            close_master
            ask_target
            tui_clear
            printf '\n  %s に接続しています…\n' "$target"
            connect || :
            ;;
    esac
done

if [ "$pi_state" = running ] || [ "$pi_state" = starting ]; then
    printf 'Piのモニターはバックグラウンドで動き続けます。次回も %s で再接続できます。\n' "$0"
fi
