#!/bin/bash
set -e

REPO="https://raw.githubusercontent.com/scannerintel/scannerintel-node/main"
INSTALL_DIR="/opt/scannerintel-node"
CONFIG_DIR="/etc/scannerintel"
SERVICE_USER="scannerintel"
API_URL="https://api.scannerintel.com"
LOG="/tmp/scannerintel-install.log"

> "$LOG"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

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
        echo "  Error details:"
        echo "  ─────────────────────────────────────"
        tail -20 "$LOG" | sed 's/^/  /'
        echo "  ─────────────────────────────────────"
        echo ""
        echo "  Full log: $LOG"
        exit 1
    fi
}

# ---------------------------------------------------------------------------
# Banner
# ---------------------------------------------------------------------------

echo ""
echo "╔═══════════════════════════════════════╗"
echo "║    ScannerIntel Node Installer        ║"
echo "║  https://scannerintel.com/contribute  ║"
echo "╚═══════════════════════════════════════╝"
echo ""

# Check root
if [ "$EUID" -ne 0 ]; then
    echo "  ✗  Please run as root: sudo bash install.sh"
    exit 1
fi

# Check architecture
ARCH=$(uname -m)
DISTRO=$(cat /etc/os-release 2>/dev/null | grep PRETTY_NAME | cut -d= -f2 | tr -d '"')
echo "  Platform: ${DISTRO} (${ARCH})"
echo ""

# ---------------------------------------------------------------------------
# Installation steps
# ---------------------------------------------------------------------------

# 1. System dependencies (without ffmpeg — we install a static binary)
(
    apt-get update -qq >> "$LOG" 2>&1
    apt-get install -y -qq rtl-sdr python3 python3-yaml python3-requests curl jq bc xz-utils >> "$LOG" 2>&1
) &
spinner "Installing dependencies..."

# 2. Static ffmpeg binary
(
    case "$ARCH" in
        aarch64) FFMPEG_ARCH="arm64" ;;
        x86_64)  FFMPEG_ARCH="amd64" ;;
        armv7l)  FFMPEG_ARCH="armhf" ;;
        *)       FFMPEG_ARCH="amd64" ;;
    esac

    FFMPEG_URL="https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-${FFMPEG_ARCH}-static.tar.xz"
    FFMPEG_TMP="/tmp/ffmpeg-static.tar.xz"

    curl -sSL "$FFMPEG_URL" -o "$FFMPEG_TMP" >> "$LOG" 2>&1
    mkdir -p /tmp/ffmpeg-extract >> "$LOG" 2>&1
    tar -xf "$FFMPEG_TMP" -C /tmp/ffmpeg-extract --strip-components=1 >> "$LOG" 2>&1
    cp /tmp/ffmpeg-extract/ffmpeg /usr/local/bin/ffmpeg >> "$LOG" 2>&1
    chmod +x /usr/local/bin/ffmpeg >> "$LOG" 2>&1
    rm -rf /tmp/ffmpeg-extract "$FFMPEG_TMP" >> "$LOG" 2>&1

    # Verify
    /usr/local/bin/ffmpeg -version >> "$LOG" 2>&1
) &
spinner "Installing ffmpeg (static binary)..."

# 3. Detect RTL-SDR
RTL_OUTPUT=$(rtl_test -t 2>&1 || true)
RTL_DEVICES=$(echo "$RTL_OUTPUT" | grep -E "^\s+[0-9]" || true)
if [ -n "$RTL_DEVICES" ]; then
    printf "  ✓  Detecting RTL-SDR hardware...\n"
    echo "$RTL_DEVICES" | sed 's/^/     /'
else
    printf "  ⚠  No RTL-SDR devices detected (check USB connection)\n"
fi

# The RTL-SDR Blog V4 needs driver version 2 or newer
RTL_VERSION=$(dpkg-query -W -f '${Version}' rtl-sdr 2>/dev/null || true)
if echo "$RTL_DEVICES" | grep -q "Blog V4" && dpkg --compare-versions "${RTL_VERSION:-0}" lt 2; then
    printf "  ⚠  The RTL-SDR Blog V4 needs a newer driver than this system has (%s).\n" "$RTL_VERSION"
    printf "     It will hear little or nothing. Use Raspberry Pi OS / Debian 13 or newer.\n"
fi

# 4. Download node files
(
    set -e
    mkdir -p "$INSTALL_DIR" >> "$LOG" 2>&1
    mkdir -p "$CONFIG_DIR" >> "$LOG" 2>&1
    for f in main.py uploader.py streamer.py calibrate.py config.py logger.py p25.py run_p25.py setup_radio.py; do
        curl -fsSL "$REPO/node/$f" -o "$INSTALL_DIR/$f" >> "$LOG" 2>&1
    done
    # Also grab update.sh
    curl -fsSL "$REPO/update.sh" -o "$INSTALL_DIR/update.sh" >> "$LOG" 2>&1
    chmod +x "$INSTALL_DIR/update.sh" >> "$LOG" 2>&1
) &
spinner "Downloading node software..."

# 5. Create wrapper script
(
    cat > /usr/local/bin/scannerintel-node << 'WRAPPER'
#!/bin/bash
exec python3 /opt/scannerintel-node/main.py "$@"
WRAPPER
    chmod +x /usr/local/bin/scannerintel-node
) >> "$LOG" 2>&1

# 6. Service user
(
    if ! id "$SERVICE_USER" &>/dev/null; then
        useradd -r -s /bin/false -G plugdev "$SERVICE_USER" 2>/dev/null || \
        useradd -r -s /bin/false "$SERVICE_USER"
    fi
    usermod -aG plugdev "$SERVICE_USER" 2>/dev/null || true
) >> "$LOG" 2>&1 &
spinner "Setting up service user..."

# 7. Systemd service
(
    set -e
    for f in scannerintel-node.service scannerintel-p25.service; do
        curl -fsSL "$REPO/$f" -o "/etc/systemd/system/$f" >> "$LOG" 2>&1
    done
    systemctl daemon-reload >> "$LOG" 2>&1
) &
spinner "Installing systemd service..."

# ---------------------------------------------------------------------------
# Interactive config setup
# ---------------------------------------------------------------------------

echo ""
echo "─────────────────────────────────────────"
echo "  Node Setup"
echo "─────────────────────────────────────────"
echo ""
echo "  First a few questions about this node, then what it should receive."
echo ""

# SDR device index
read -r -p "  SDR device index [0]: " DEVICE_INDEX < /dev/tty
DEVICE_INDEX="${DEVICE_INDEX:-0}"

# Email (optional)
echo ""
echo "  Optional: link your email for free premium access."
read -r -p "  Email address (Enter to skip): " EMAIL < /dev/tty

# Location (optional — geocoded automatically)
echo ""
echo "  Location (helps place you on the coverage map)"

LAT=""
LON=""
LOCATION_DESC=""

while true; do
    read -r -p "  Street address or description (include city and state): " ADDRESS < /dev/tty

    # Empty = skip
    [ -z "$ADDRESS" ] && break

    LOCATION_DESC="$ADDRESS"
    ENCODED=$(printf '%s' "$ADDRESS" | python3 -c "import sys, urllib.parse; print(urllib.parse.quote(sys.stdin.read()))" 2>/dev/null || true)
    if [ -z "$ENCODED" ]; then
        break
    fi

    GEO_RESULT=$(curl -s "https://nominatim.openstreetmap.org/search?q=$ENCODED&format=json&limit=5" \
        -H "User-Agent: scannerintel-node-installer/1.0" 2>/dev/null || true)
    COUNT=$(echo "$GEO_RESULT" | jq 'length' 2>/dev/null || echo "0")

    if [ "$COUNT" -eq 0 ] || [ "$COUNT" = "" ]; then
        echo "  No results found. Try a different address."
        continue
    fi

    SELECTED=""

    if [ "$COUNT" -eq 1 ]; then
        DISPLAY_NAME=$(echo "$GEO_RESULT" | jq -r '.[0].display_name' 2>/dev/null)
        echo "  Found 1 match:"
        echo "    1) ${DISPLAY_NAME}"
        read -r -p "  Is this correct? [Y/n]: " CONFIRM < /dev/tty
        CONFIRM="${CONFIRM:-Y}"
        case "$CONFIRM" in
            [Nn]*)
                echo ""
                continue
                ;;
            *)
                SELECTED=0
                ;;
        esac
    else
        echo "  Multiple matches found:"
        for idx in $(seq 0 $((COUNT - 1))); do
            NAME=$(echo "$GEO_RESULT" | jq -r ".[$idx].display_name" 2>/dev/null)
            echo "    $((idx + 1))) ${NAME}"
        done
        NONE_OPT=$((COUNT + 1))
        echo "    ${NONE_OPT}) None of these -- enter a different address"
        read -r -p "  Select [1-${NONE_OPT}]: " PICK < /dev/tty
        PICK="${PICK:-0}"
        if [ "$PICK" -eq "$NONE_OPT" ] 2>/dev/null; then
            echo ""
            continue
        elif [ "$PICK" -ge 1 ] 2>/dev/null && [ "$PICK" -le "$COUNT" ] 2>/dev/null; then
            SELECTED=$((PICK - 1))
        else
            echo "  Invalid selection. Try again."
            echo ""
            continue
        fi
    fi

    LAT=$(echo "$GEO_RESULT" | jq -r ".[$SELECTED].lat // empty" 2>/dev/null || true)
    LON=$(echo "$GEO_RESULT" | jq -r ".[$SELECTED].lon // empty" 2>/dev/null || true)
    DISPLAY_NAME=$(echo "$GEO_RESULT" | jq -r ".[$SELECTED].display_name // empty" 2>/dev/null || true)

    if [ -n "$LAT" ] && [ -n "$LON" ]; then
        printf "  ✓  Location set: %s (%s, %s)\n" "$DISPLAY_NAME" "$LAT" "$LON"
    fi
    break
done

echo ""

# Build config.yml
(
    cat > "$CONFIG_DIR/config.yml" << CFGEOF
# ScannerIntel Node Configuration
# To change what this node receives: sudo scannerintel-node --setup

server:
  url: $API_URL
CFGEOF

    if [ -n "$EMAIL" ]; then
        echo "" >> "$CONFIG_DIR/config.yml"
        echo "email: $(jq -Rn --arg v "$EMAIL" '$v')" >> "$CONFIG_DIR/config.yml"
    fi

    cat >> "$CONFIG_DIR/config.yml" << CFGEOF

node:
  device_index: ${DEVICE_INDEX}
  bias_tee: false
  location:
CFGEOF

    if [ -n "$LAT" ] && [ -n "$LON" ]; then
        echo "    lat: ${LAT}" >> "$CONFIG_DIR/config.yml"
        echo "    lon: ${LON}" >> "$CONFIG_DIR/config.yml"
    else
        echo "    lat: null" >> "$CONFIG_DIR/config.yml"
        echo "    lon: null" >> "$CONFIG_DIR/config.yml"
    fi

    if [ -n "$LOCATION_DESC" ]; then
        echo "    description: $(jq -Rn --arg v "$LOCATION_DESC" '$v')" >> "$CONFIG_DIR/config.yml"
    else
        echo "    description: null" >> "$CONFIG_DIR/config.yml"
    fi

    # The config holds an address and email: only root and the node may read it
    chown root:"$SERVICE_USER" "$CONFIG_DIR/config.yml"
    chmod 640 "$CONFIG_DIR/config.yml"
) &
spinner "Writing configuration..."

# ---------------------------------------------------------------------------
# Analog channel or P25 radio system
# ---------------------------------------------------------------------------

MODE="analog"
if ! /usr/local/bin/scannerintel-node --setup --no-restart --config "$CONFIG_DIR/config.yml" < /dev/tty; then
    echo ""
    echo "  This node starts with an analog channel for now."
    echo "  To choose again later: sudo scannerintel-node --setup"
    # Left over from an earlier installation, it would keep the dongle busy
    systemctl disable --now scannerintel-p25 > /dev/null 2>&1 || true
fi
if grep -q '^  mode: p25' "$CONFIG_DIR/config.yml"; then
    MODE="p25"
fi
echo ""

# ---------------------------------------------------------------------------
# Register with server
# ---------------------------------------------------------------------------

# Build hardware fingerprint the same way the Python client does
CPU_SERIAL=$(cat /proc/cpuinfo 2>/dev/null | grep "^Serial" | awk -F: '{print $2}' | tr -d ' ' || true)
MAC_ADDR=""
for iface in /sys/class/net/*/address; do
    iface_name=$(basename "$(dirname "$iface")")
    [ "$iface_name" = "lo" ] && continue
    mac=$(cat "$iface" 2>/dev/null || true)
    if [ -n "$mac" ] && [ "$mac" != "00:00:00:00:00:00" ]; then
        MAC_ADDR="$mac"
        break
    fi
done

if [ -n "$CPU_SERIAL" ] || [ -n "$MAC_ADDR" ]; then
    FP_INPUT=""
    [ -n "$CPU_SERIAL" ] && FP_INPUT="${CPU_SERIAL}"
    [ -n "$MAC_ADDR" ] && FP_INPUT="${FP_INPUT:+${FP_INPUT}|}${MAC_ADDR}"
    HW_FINGERPRINT=$(echo -n "$FP_INPUT" | sha256sum | awk '{print $1}')
else
    FP_INPUT="$(hostname)|$(uname -m)"
    HW_FINGERPRINT=$(echo -n "$FP_INPUT" | sha256sum | awk '{print $1}')
fi

# Build registration JSON
NODE_VERSION=$(grep -oP "^VERSION = '\K[0-9.]+" "$INSTALL_DIR/config.py" 2>/dev/null || echo "unknown")
REG_JSON="{\"hardware_fingerprint\":\"${HW_FINGERPRINT}\",\"software_version\":\"${NODE_VERSION}\",\"platform\":\"linux_${ARCH}\"}"

if [ -n "$EMAIL" ]; then
    REG_JSON=$(echo "$REG_JSON" | jq --arg e "$EMAIL" '. + {email: $e}')
fi
if [ -n "$LAT" ] && [ -n "$LON" ]; then
    REG_JSON=$(echo "$REG_JSON" | jq --argjson lat "$LAT" --argjson lon "$LON" '. + {latitude: $lat, longitude: $lon}')
fi
if [ -n "$LOCATION_DESC" ]; then
    REG_JSON=$(echo "$REG_JSON" | jq --arg d "$LOCATION_DESC" '. + {location_description: $d}')
fi

# A P25 node registers by itself, together with its radio system
if [ "$MODE" = "analog" ]; then
    (
        curl -sS -X POST \
            -H "Content-Type: application/json" \
            -d "$REG_JSON" \
            "${API_URL}/api/v1/nodes/register" \
            -o /tmp/scannerintel-reg.json >> "$LOG" 2>&1
    ) &
    spinner "Registering with ScannerIntel..."
fi

# Parse response
REG_RESP=$(cat /tmp/scannerintel-reg.json 2>/dev/null || echo "{}")
rm -f /tmp/scannerintel-reg.json

NODE_ID=$(echo "$REG_RESP" | jq -r '.device_id // empty' 2>/dev/null || true)
FACILITY_NAME=$(echo "$REG_RESP" | jq -r '.assigned_facility.facility_name // empty' 2>/dev/null || true)
FACILITY_FREQ=$(echo "$REG_RESP" | jq -r '.assigned_facility.frequency_hz // empty' 2>/dev/null || true)
FACILITY_MOD=$(echo "$REG_RESP" | jq -r '.assigned_facility.modulation // "am"' 2>/dev/null || true)

# ---------------------------------------------------------------------------
# Start now and on every boot
# ---------------------------------------------------------------------------

(
    set -e
    systemctl enable scannerintel-node >> "$LOG" 2>&1
    systemctl restart scannerintel-node >> "$LOG" 2>&1
) &
spinner "Starting the node..."

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

echo ""
echo "╔═══════════════════════════════════════╗"
echo "║    Installation Complete! 🎉           ║"
echo "╚═══════════════════════════════════════╝"
echo ""

if [ -n "$NODE_ID" ] && [ "$NODE_ID" != "null" ]; then
    echo "  Node ID:   ${NODE_ID}"
else
    echo "  Node ID:   (will be assigned on first start)"
fi

if [ "$MODE" = "p25" ]; then
    echo "  Receives:  P25 radio system"
    echo "  Status:    Looking for the best tower, which takes a few minutes"
    echo "             Check with: sudo scannerintel-node --test"
elif [ -n "$FACILITY_FREQ" ] && [ "$FACILITY_FREQ" != "null" ]; then
    FREQ_MHZ=$(echo "scale=3; $FACILITY_FREQ / 1000000" | bc)
    MOD_UPPER=$(echo "$FACILITY_MOD" | tr '[:lower:]' '[:upper:]')
    if [ -n "$FACILITY_NAME" ] && [ "$FACILITY_NAME" != "null" ]; then
        echo "  Assigned:  ${FACILITY_NAME}  ${FREQ_MHZ} MHz ${MOD_UPPER}"
    else
        echo "  Assigned:  ${FREQ_MHZ} MHz ${MOD_UPPER}"
    fi
    echo "  Status:    Calibrating on first start..."
else
    echo "  Assigned:  No coverage gaps in your area right now"
    echo "  Status:    Waiting (visit scannerintel.com/contribute)"
fi

echo ""
echo "  Logs:      journalctl -u scannerintel-node -f"
echo "  Update:    sudo bash $INSTALL_DIR/update.sh"
echo "  Change:    sudo scannerintel-node --setup"
echo ""
echo "  Thank you for contributing to ScannerIntel!"
echo ""
