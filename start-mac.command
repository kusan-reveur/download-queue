#!/bin/sh
# Double-click this file in Finder to start.
cd "$(dirname "$0")" || exit 1
python3 download_queue.py "$@"
printf '\nPress Return to close. '
read -r _
