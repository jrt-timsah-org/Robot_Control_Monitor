#!/bin/sh
set -eu
cd /home/admin/Robot_Control_Monitor
umask 077
dir="$HOME/.cache/robot-control-monitor/remote"
mkdir -p "$dir"
chmod 700 "$dir"
exec 9>"$dir/lock"
flock -n 9 || exit 1
./configure-hdmi.sh
rm -f "$dir/vnc.sock"
X0tigervnc -display "$DISPLAY" -rfbport -1 -rfbunixpath "$dir/vnc.sock" -rfbunixmode 0600 -SecurityTypes None -SendCutText=0 -AcceptCutText=0 -FrameRate=24 &
ROBOT_MONITOR_HDMI_CONFIGURED=1 exec ./launch-pi.sh --x-session
