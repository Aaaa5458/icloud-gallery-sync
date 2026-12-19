#!/data/data/com.termux/files/usr/bin/sh
# Termux:Boot startup script.
# Copy to ~/.termux/boot/igsync.sh and `chmod +x` it, then install Termux:Boot.
termux-wake-lock
sleep 20
mkdir -p "$HOME/.local/state/igsync"
exec igsync run >> "$HOME/.local/state/igsync/termux.log" 2>&1
