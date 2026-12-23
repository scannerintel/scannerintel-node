#!/usr/bin/env python3
"""
ScannerIntel Node Client
Captures radio audio and sends it to the ScannerIntel contributor network.
https://scannerintel.com/contribute
"""

import argparse
import hashlib
import os
import platform
import signal
import sys
import threading
import time
from typing import Optional

# Allow imports from the node package directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from calibrate import CalibrationError, Calibrator
from config import CONFIG_PATHS, Config, load_config
from streamer import Streamer
from uploader import AssignedFacility, NodeState, Uploader
from logger import get_logger

log = get_logger('main')

RETRY_SECONDS = 5               # first wait after a failure, doubled each time
MAX_RETRY_SECONDS = 300
NO_ASSIGNMENT_SECONDS = 900     # how often to ask again when nothing needs covering
STABLE_SECONDS = 300            # a run this long clears earlier failures

BANNER = """
╔═══════════════════════════════════════╗
║       ScannerIntel Node v1.2.0        ║
║   https://scannerintel.com/contribute ║
╚═══════════════════════════════════════╝
"""


def get_hardware_fingerprint() -> str:
    """Generate a stable hardware fingerprint from CPU serial and MAC address."""
    components = []

    # CPU serial (Raspberry Pi specific)
    try:
        with open('/proc/cpuinfo') as f:
            for line in f:
                if line.startswith('Serial'):
                    components.append(line.split(':')[1].strip())
                    break
    except Exception:
        pass

    # MAC address of first non-loopback interface
    try:
        net_dir = '/sys/class/net'
        for iface in sorted(os.listdir(net_dir)):
            if iface == 'lo':
                continue
            addr_path = os.path.join(net_dir, iface, 'address')
            with open(addr_path) as f:
                mac = f.read().strip()
            if mac and mac != '00:00:00:00:00:00':
                components.append(mac)
                break
    except Exception:
        pass

    # Fallback: use hostname + platform
    if not components:
        components.append(platform.node())
        components.append(platform.machine())

    fingerprint = '|'.join(components)
    return hashlib.sha256(fingerprint.encode()).hexdigest()


def register(config: Config, uploader: Uploader, fingerprint: str,
             stop: threading.Event, attempts: Optional[int] = None) -> Optional[NodeState]:
    """Register with the server, retrying until it works, `stop` is set or attempts run out."""
    location = config.node.location
    delay = RETRY_SECONDS
    attempt = 0
    while not stop.is_set():
        attempt += 1
        try:
            state = uploader.register(
                hardware_fingerprint=fingerprint,
                email=config.email,
                lat=location.lat,
                lon=location.lon,
                description=location.description,
            )
            log.info("Node registered", device_id=state.device_id)
            return state
        except Exception as e:
            if attempts and attempt >= attempts:
                raise
            log.warning("Registration failed, retrying",
                        attempt=attempt, delay=delay, error=str(e))
        stop.wait(delay)
        delay = min(delay * 2, MAX_RETRY_SECONDS)
    return None


def make_calibrator(config: Config, facility: AssignedFacility,
                    stop: threading.Event) -> Calibrator:
    return Calibrator(
        device_index=config.node.device_index,
        frequency_hz=facility.frequency_hz,
        modulation=facility.modulation,
        bias_tee=config.node.bias_tee,
        fixed_gain=config.node.fixed_gain,
        fixed_squelch=config.node.fixed_squelch,
        stop=stop,
    )


def run_node(config: Config, uploader: Uploader, fingerprint: str, stop: threading.Event):
    """Register, calibrate and stream, starting over whenever something fails."""
    failures = 0
    while not stop.is_set():
        state = register(config, uploader, fingerprint, stop)
        if state is None:
            return
        facility = state.facility
        if not facility:
            log.info("No frequency needs covering here right now, will ask again later")
            stop.wait(NO_ASSIGNMENT_SECONDS)
            continue

        log.info("Assigned", name=facility.name, modulation=facility.modulation,
                 frequency_mhz=f"{facility.frequency_hz / 1e6:.3f}")
        started = time.monotonic()
        try:
            levels = make_calibrator(config, facility, stop).levels()
        except (CalibrationError, OSError) as e:
            if stop.is_set():
                return
            log.error("Radio is not working, will try again", error=str(e))
        else:
            reason = Streamer(
                stream_key=facility.stream_key,
                frequency_hz=facility.frequency_hz,
                modulation=facility.modulation,
                device_index=config.node.device_index,
                gain=levels.gain,
                squelch=levels.squelch,
                bias_tee=config.node.bias_tee,
                uploader=uploader,
            ).run(stop)
            if reason == 'stopped':
                return

        failures = 1 if time.monotonic() - started > STABLE_SECONDS else failures + 1
        stop.wait(min(RETRY_SECONDS * 2 ** (failures - 1), MAX_RETRY_SECONDS))


def check_setup(config: Config, uploader: Uploader, fingerprint: str,
                stop: threading.Event, recalibrate: bool) -> int:
    """--test and --calibrate: one pass with plain messages. Returns an exit code."""
    try:
        state = register(config, uploader, fingerprint, stop, attempts=3)
    except Exception as e:
        print(f"Could not register with {config.server.url}: {e}")
        return 1
    if state is None:
        return 1
    if not state.facility:
        print("Registered, but no frequency needs covering in your area right now.")
        return 0
    facility = state.facility
    print(f"Assigned: {facility.name or 'unnamed'}, "
          f"{facility.frequency_hz / 1e6:.3f} MHz {facility.modulation.upper()}")
    try:
        levels = make_calibrator(config, facility, stop).levels(force=recalibrate)
    except (CalibrationError, OSError) as e:
        print(f"Radio problem: {e}")
        print("If the node service is running it is already using the radio. "
              "Stop it first: sudo systemctl stop scannerintel-node")
        return 1
    print(f"Gain: {levels.gain}  Squelch: {levels.squelch}")
    return 0


def check_p25() -> int:
    """--test in P25 mode: what the running node receives. Returns an exit code."""
    from p25 import GOOD_RATE, load_status
    status = load_status()
    # A node that waits before trying again updates this every 15 minutes
    if time.time() - status.get('updated', 0) > 1200:
        print("The node is not running. Start it with: sudo systemctl start scannerintel-node")
        return 1
    print(f"Radio system: {status['system'] or 'none yet'}")
    if status['tower']:
        quality = 'good' if status['decode_rate'] >= GOOD_RATE else 'weak'
        print(f"Tower: {status['tower']}, decoding {status['decode_rate']:.0f} of about 40 messages "
              f"per second ({quality})")
    print(f"Calls sent since the start: {status['calls_sent']}")
    if status['low_voltage']:
        print("The Raspberry Pi reports low voltage. Use its official power supply.")
    if status['problem']:
        print(f"Problem: {status['problem']}")
        return 1
    return 0


def run_setup(path: Optional[str], restart: bool) -> int:
    try:
        from setup_radio import main as setup
    except ImportError:
        print("Some files are missing. Run the updater once more, then try again:\n"
              "  sudo bash /opt/scannerintel-node/update.sh")
        return 1
    path = path or next((p for p in CONFIG_PATHS if os.path.exists(p)), CONFIG_PATHS[-1])
    return setup(path, restart)


def main():
    print(BANNER)

    parser = argparse.ArgumentParser(description='ScannerIntel Node Client')
    parser.add_argument('--config', help='Path to config.yml')
    parser.add_argument('--test', action='store_true',
                        help='Check registration and the radio, then exit')
    parser.add_argument('--calibrate', action='store_true',
                        help='Measure gain and squelch again, then exit')
    parser.add_argument('--setup', action='store_true',
                        help='Choose what to receive: an analog channel or a P25 system')
    parser.add_argument('--no-restart', action='store_true',
                        help='With --setup: leave starting the node to the caller')
    args = parser.parse_args()

    if args.setup:
        sys.exit(run_setup(args.config, restart=not args.no_restart))

    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as e:
        print(f"CONFIG ERROR: {e}")
        sys.exit(1)

    p25 = config.radio.mode == 'p25'
    if p25 and args.calibrate:
        print("P25 mode sets the gain by itself.")
        sys.exit(0)
    if p25 and args.test:
        sys.exit(check_p25())

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    uploader = Uploader(server_url=config.server.url)
    fingerprint = get_hardware_fingerprint()

    if args.test or args.calibrate:
        sys.exit(check_setup(config, uploader, fingerprint, stop, recalibrate=args.calibrate))

    if p25:
        from p25 import run     # not in every install, see update.sh
        run(config, uploader, fingerprint, stop)
    else:
        run_node(config, uploader, fingerprint, stop)
    log.info("Node stopped")


if __name__ == '__main__':
    main()
