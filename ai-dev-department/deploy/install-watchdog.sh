#!/bin/bash
# Replaced by deploy/fix-1033.sh (diagnosis + two tunnel copies + memory limits + watchdog).
exec bash "$(dirname "$0")/fix-1033.sh" "$@"
