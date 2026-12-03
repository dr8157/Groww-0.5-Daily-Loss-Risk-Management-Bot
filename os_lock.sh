#!/bin/sh
# Optional hard lock (needs root). Makes config.json immutable during market hours so even you cannot save an edit.
# Install as root's crontab (times are server-local; use IST):
#   14 9  * * 1-5  /path/to/os_lock.sh lock   /path/to/config.json
#   40 15 * * 1-5  /path/to/os_lock.sh unlock /path/to/config.json
# Best results: run the guard as a different user than you, and keep root/sudo away from your login user.
case "$1" in lock) chattr +i "$2" ;; unlock) chattr -i "$2" ;; *) echo "usage: $0 lock|unlock <config>"; exit 1 ;; esac
