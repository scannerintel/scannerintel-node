#!/bin/bash
set -e

REPO="https://raw.githubusercontent.com/scannerintel/scannerintel-node/main"
INSTALL_DIR="/opt/scannerintel-node"
LOG="/tmp/scannerintel-update.log"

> "$LOG"

spinner() {
    local pid=$!
    local spin='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    local i=0
    while kill -0 "$pid" 2>/dev/null; do
        printf "\r  ${spin:$i:1}  %s" "$1"
        i=$(( (i+1) % 10 ))
        sleep 0.1
    done
    wait "$pid"
    local exit_code=$?
    if [ $exit_code -eq 0 ]; then
        printf "\r  ✓  %s\n" "$1"
    else
        printf "\r  ✗  %s FAILED\n" "$1"
        echo ""
        tail -20 "$LOG" | sed 's/^/  /'
        echo ""
        echo "  Full log: $LOG"
        exit 1
    fi
}

echo ""
echo "╔═══════════════════════════════════════╗"
echo "║    ScannerIntel Node Updater          ║"
echo "╚═══════════════════════════════════════╝"
echo ""

# Check root
if [ "$EUID" -ne 0 ]; then
    echo "  ✗  Please run as root: sudo bash update.sh"
    exit 1
fi

# Read current version before updating
OLD_VERSION="unknown"
if [ -f "$INSTALL_DIR/main.py" ]; then
    OLD_VERSION=$(grep -oP "Node v\K[0-9.]+" "$INSTALL_DIR/main.py" 2>/dev/null || echo "unknown")
fi

# Everything is downloaded before anything is replaced, so a failed download
# leaves the working version in place.
NEW=$(mktemp -d)
trap 'rm -rf "$NEW"' EXIT
(
    set -e
    for f in main.py uploader.py streamer.py calibrate.py config.py logger.py; do
        curl -fsSL "$REPO/node/$f" -o "$NEW/$f" >> "$LOG" 2>&1
    done
    for f in install.sh update.sh requirements.txt scannerintel-node.service; do
        curl -fsSL "$REPO/$f" -o "$NEW/$f" >> "$LOG" 2>&1
    done
) &
spinner "Downloading latest node files..."

# mv swaps each file in one step, which also keeps this running script intact
(
    set -e
    chmod 644 "$NEW"/*
    chmod 755 "$NEW/update.sh"
    mv "$NEW/scannerintel-node.service" /etc/systemd/system/scannerintel-node.service
    mv "$NEW"/* "$INSTALL_DIR/"
    chown root:scannerintel /etc/scannerintel/config.yml >> "$LOG" 2>&1
    chmod 640 /etc/scannerintel/config.yml >> "$LOG" 2>&1
    systemctl daemon-reload >> "$LOG" 2>&1
) &
spinner "Updating service files..."

# Install any new Python dependencies
(
    pip3 install -r "$INSTALL_DIR/requirements.txt" --quiet --break-system-packages >> "$LOG" 2>&1 || true
) &
spinner "Checking dependencies..."

# Read new version
NEW_VERSION="unknown"
if [ -f "$INSTALL_DIR/main.py" ]; then
    NEW_VERSION=$(grep -oP "Node v\K[0-9.]+" "$INSTALL_DIR/main.py" 2>/dev/null || echo "unknown")
fi

# Restart the service if it is running, or if it had given up after errors
echo ""
if systemctl is-active --quiet scannerintel-node 2>/dev/null || \
        systemctl is-failed --quiet scannerintel-node 2>/dev/null; then
    (
        systemctl restart scannerintel-node >> "$LOG" 2>&1
    ) &
    spinner "Restarting service..."
else
    printf "  ─  Service not running (start with: sudo systemctl start scannerintel-node)\n"
fi

echo ""
echo "  Updated: v${OLD_VERSION} → v${NEW_VERSION}"
echo ""
echo "  Config preserved: /etc/scannerintel/config.yml"
echo "  Logs: journalctl -u scannerintel-node -f"
echo ""
