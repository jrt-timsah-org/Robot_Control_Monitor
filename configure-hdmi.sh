#!/bin/sh
# The dedicated X session uses one HDMI display and its advertised preferred mode.
command -v xrandr >/dev/null 2>&1 || exit 0
outputs=$(xrandr --query 2>/dev/null) || exit 0
hdmi=$(printf '%s\n' "$outputs" | awk '$2 == "connected" && $1 ~ /^HDMI/ { print $1; exit }')
[ -n "$hdmi" ] || exit 0
set -- --output "$hdmi" --auto --primary
for output in $(printf '%s\n' "$outputs" | awk '$2 == "connected" { print $1 }'); do
    [ "$output" = "$hdmi" ] || set -- "$@" --output "$output" --off
done
xrandr "$@" || printf 'Could not select the preferred HDMI display mode; using the current mode.\n' >&2
