#!/bin/sh
set -eu
for peer in p100-lab-scream-ds41.service p100-lab-scream-mg.service p100-lab-scream-m5n.service p100-lab-everflow.service p100-lab-scream-q4e.service p100-lab-scream.service p100-lab-scream-512k.service p100-scream-build.service p100-scream-setup.service; do
    [ "$peer" != "$1" ] || continue
    state=$(/usr/bin/systemctl --user show "$peer" --property=ActiveState --value)
    case "$state" in
        inactive|failed) ;;
        *) printf '%s is using or starting on the GPUs\n' "$peer" >&2; exit 1 ;;
    esac
done
sample=$(/usr/bin/nvidia-smi --query-gpu=memory.free,temperature.gpu --format=csv,noheader,nounits)
printf '%s\n' "$sample" | awk -F, 'NF != 2 || $1 !~ /^[[:space:]]*[0-9]+[[:space:]]*$/ ||
    $2 !~ /^[[:space:]]*[0-9]+[[:space:]]*$/ || $1 < 14000 || $2 >= 75 { bad=1 }
    END { if (bad || NR < 2) { print "All P100s must be idle and below 75 C" > "/dev/stderr"; exit 1 } }'
