#!/bin/sh
# Match the display's physical aspect ratio when its preferred mode is unsuitable.
command -v xrandr >/dev/null 2>&1 || exit 0
outputs=$(xrandr --query 2>/dev/null) || exit 0
hdmi=$(printf '%s\n' "$outputs" | awk '$2 == "connected" && $1 ~ /^HDMI/ { print $1; exit }')
[ -n "$hdmi" ] || exit 0
mode=$(printf '%s\n' "$outputs" | awk -v output="$hdmi" -v native="${ROBOT_MONITOR_NATIVE_HDMI:-0}" '
    $1 == output && $2 == "connected" {
        active = 1
        for (i = 1; i <= NF - 2; i++) {
            if ($i ~ /^[0-9]+mm$/ && $(i+1) == "x" && $(i+2) ~ /^[0-9]+mm$/) {
                w = $i + 0; h = $(i+2) + 0
                if (w > 0 && h > 0) ratio = w / h
            }
        }
        next
    }
    active && /^[^[:space:]]/ { active = 0 }
    active && $1 ~ /^[0-9]+x[0-9]+$/ {
        if ($0 ~ /[+]/) preferred = $1
        if ($1 == "1280x720" && $2 + 0 >= 50) has720 = 1
        if (!ratio) next
        split($1, size, "x")
        diff = size[1] / size[2] - ratio
        if (diff < 0) diff = -diff
        area = size[1] * size[2]
        if (diff / ratio < 0.08 && area > best_area) {
            best_area = area; best = $1
        }
    }
    END {
        # Reduce full-screen Tk copies on large 16:9 displays only. Never
        # change the selected aspect ratio or upscale a smaller panel.
        split(best ? best : preferred, chosen, "x")
        if (!native && has720 && chosen[1] > 1280 && chosen[1]*9 == chosen[2]*16)
            best = "1280x720"
        print best
    }
')
if [ -n "$mode" ]; then
    printf 'HDMI output %s: selecting %s to match display aspect ratio.\n' "$hdmi" "$mode"
    set -- --output "$hdmi" --mode "$mode" --primary
else
    set -- --output "$hdmi" --auto --primary
fi
for output in $(printf '%s\n' "$outputs" | awk '$2 == "connected" { print $1 }'); do
    [ "$output" = "$hdmi" ] || set -- "$@" --output "$output" --off
done
xrandr "$@" || printf 'Could not select the HDMI display mode; using the current mode.\n' >&2
