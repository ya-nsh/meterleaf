#!/bin/sh
# Meterleaf per-user uninstaller.
# Removes only the files created by install.sh. No root privileges are needed.

set -eu

APP_NAME=meterleaf

: "${HOME:?HOME must be set}"

DATA_DIR=$HOME/.local/share/$APP_NAME
BIN_DIR=$HOME/.local/bin
APPS_DIR=$HOME/.local/share/applications
LAUNCHER=$BIN_DIR/$APP_NAME
DESKTOP_FILE=$APPS_DIR/$APP_NAME.desktop

DATA_FILES="meterleaf.py metrics.py activity.py views.py eventlog.py processes.py journal.py gpu.py indicator.py meterleaf.svg"

say() {
    printf '%s\n' "$*"
}

remove_file() {
    if [ -e "$1" ] || [ -L "$1" ]; then
        rm -f -- "$1"
        say "removed $1"
    else
        say "not installed: $1"
    fi
}

remove_file "$LAUNCHER"
remove_file "$DESKTOP_FILE"
remove_file "${XDG_CONFIG_HOME:-$HOME/.config}/autostart/meterleaf.desktop"

for file in $DATA_FILES; do
    remove_file "$DATA_DIR/$file"
done

# Python bytecode created by running the application is ours as well.
if [ -d "$DATA_DIR/__pycache__" ]; then
    for module in meterleaf metrics activity views eventlog processes journal gpu indicator; do
        rm -f -- "$DATA_DIR"/__pycache__/"$module".*.pyc
    done
    rmdir -- "$DATA_DIR/__pycache__" 2>/dev/null &&
        say "removed $DATA_DIR/__pycache__" || true
fi

# Remove directories only when they are empty; unrelated files are kept.
rmdir -- "$DATA_DIR" 2>/dev/null && say "removed $DATA_DIR" || true

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q -- "$APPS_DIR" >/dev/null 2>&1 || true
fi

say "Meterleaf is uninstalled."
