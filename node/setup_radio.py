"""`scannerintel-node --setup`: choose between one analog channel and a P25 radio system."""
import json
import os
import re
import shutil
import subprocess
import sys

import requests

from config import load_config
from run_p25 import IMAGE

TIMEOUT = 20
NEEDED_BYTES = 3_000_000_000    # Trunk Recorder takes about 1.8 GB while it is unpacked

# Where P25 systems are, in MHz. The server accepts the same ranges.
P25_BANDS = ((136, 174), (380, 512), (764, 776), (851, 870), (935, 941))
MAX_CONTROL_CHANNELS = 8

INTRO = """
What should this node receive?

  1) One analog channel. The server picks it: air traffic, or analog police,
     fire or EMS. Works on a Raspberry Pi 3B+ or newer.
  2) A digital P25 radio system, which many police and fire departments use.
     Needs a Raspberry Pi 4 or newer and downloads about 350 MB.
     Encrypted channels cannot be heard.
"""

TYPED_INTRO = """
Look your county up on https://www.radioreference.com/db/ and open its P25 system
under "Trunked Radio Systems". In the list of sites, find the one nearest to you.
Its control channels are the coloured frequencies.
"""


class SetupError(Exception):
    pass


# -- this machine -----------------------------------------------------------

def run_command(*args):
    try:
        done = subprocess.run(args, stdin=subprocess.DEVNULL)
    except OSError as e:
        raise SetupError(f"Could not run {args[0]}: {e}") from None
    if done.returncode != 0:
        raise SetupError(f"This command failed: {' '.join(args)}")


def pi_model() -> str:
    try:
        with open('/proc/device-tree/model') as f:
            return f.read().strip('\0\n ')
    except OSError:
        return ''


def is_64_bit() -> bool:
    return sys.maxsize > 2 ** 32


def has_docker() -> bool:
    return shutil.which('docker') is not None


def free_bytes() -> int:
    return shutil.disk_usage('/var/lib').free


def service_installed() -> bool:
    return os.path.exists('/etc/systemd/system/scannerintel-p25.service')


def check_machine():
    model = pi_model()
    if 'Raspberry Pi' in model and not re.search(r'(Raspberry Pi|Compute Module) [4-9]', model):
        raise SetupError(f"P25 needs a Raspberry Pi 4 or newer. This is a {model}")
    if not is_64_bit():
        raise SetupError("P25 needs a 64-bit system. Install the 64-bit version of Raspberry Pi OS")
    if free_bytes() < NEEDED_BYTES:
        raise SetupError(f"P25 needs {NEEDED_BYTES / 1e9:.0f} GB of free space. "
                         f"There is {free_bytes() / 1e9:.1f} GB")
    if not service_installed():
        raise SetupError("Some files are missing. Run the updater, then try again: "
                         "sudo bash /opt/scannerintel-node/update.sh")


def install_recorder():
    if not has_docker():
        print("\nInstalling Docker, which runs Trunk Recorder...")
        run_command('apt-get', 'install', '-y', '-qq', 'docker.io')
        run_command('systemctl', 'enable', '--now', 'docker')
    print("\nDownloading Trunk Recorder. On a Raspberry Pi this takes several minutes...")
    run_command('docker', 'pull', IMAGE)


# -- questions --------------------------------------------------------------

def ask_valid(ask, question: str, check, hint: str):
    """Ask until `check` accepts the answer and returns something other than None."""
    while True:
        value = check(ask(question).strip())
        if value is not None:
            return value
        print(f"  {hint}")


def check_state(text: str):
    return text.upper() if re.fullmatch(r'[A-Za-z]{2}', text) else None


def check_number(highest: int):
    return lambda text: int(text) if text.isascii() and text.isdigit() and 1 <= int(text) <= highest else None


def check_channels(text: str):
    """Frequencies in MHz, separated by spaces or commas."""
    try:
        channels = list(dict.fromkeys(float(part) for part in text.replace(',', ' ').split()))
    except ValueError:
        return None
    if not 1 <= len(channels) <= MAX_CONTROL_CHANNELS:
        return None
    if not all(any(low <= c <= high for low, high in P25_BANDS) for c in channels):
        return None
    return channels


def choose_system(config, ask) -> dict:
    """The radio section for the config file."""
    location = config.node.location
    if location.lat is not None and location.lon is not None:
        where = {'lat': location.lat, 'lon': location.lon}
    else:
        where = {'state': ask_valid(ask, "\nYour state (two letters): ", check_state,
                                    "Two letters, for example OH")}
    try:
        answer = requests.get(f"{config.server.url}/api/v1/nodes/radio-systems", params=where, timeout=TIMEOUT)
        answer.raise_for_status()
        systems = answer.json()['radio_systems']
    except (requests.exceptions.RequestException, ValueError, KeyError) as e:
        raise SetupError(f"Could not get the list of radio systems: {e}") from None

    choice = len(systems) + 1
    if systems:
        print("\nRadio systems near you:\n")
        for number, system in enumerate(systems, 1):
            place = ', '.join(filter(None, (system.get('county') and f"{system['county']} County", system['state'])))
            away = system.get('distance_km')
            print(f"  {number}) {system['name']} ({place}" + (f", {away:.0f} km away)" if away is not None else ")"))
        print(f"  {choice}) Another system\n")
        choice = ask_valid(ask, f"Which one? [1-{choice}]: ", check_number(choice), "Type one of the numbers")
    else:
        print("\nNobody has added a radio system near you yet, so you can be the first.")
    if choice <= len(systems):
        return {'mode': 'p25', 'system_id': systems[choice - 1]['id']}

    print(TYPED_INTRO)
    text = lambda t: t[:100] or None
    system = {
        'name': ask_valid(ask, "Name of the system: ", text, "Type its name"),
        'county': ask_valid(ask, "County: ", text, "Type the county"),
        'state': ask_valid(ask, "State (two letters): ", check_state, "Two letters, for example OH"),
        'control_channels': ask_valid(
            ask, "Control channels in MHz, separated by spaces: ", check_channels,
            f"Type 1 to {MAX_CONTROL_CHANNELS} frequencies, for example: 773.40625 774.15625"),
    }
    print("\nThanks. Its calls are used once ScannerIntel has confirmed the system.")
    return {'mode': 'p25', 'system': system}


# -- the config file --------------------------------------------------------

def set_radio(text: str, radio: dict) -> str:
    """Replace the radio section and leave the rest of the file as it is."""
    # Up to the next line that starts in the first column
    text = re.sub(r'^radio:.*\n?(?:(?:[ \t].*|#.*|)\n)*', '', text, flags=re.M)
    text = text.rstrip('\n') + '\n'
    if radio['mode'] == 'analog':
        return text
    lines = ['', 'radio:', '  mode: p25']
    if 'system_id' in radio:
        lines.append(f"  system_id: {json.dumps(radio['system_id'])}")
    else:
        lines.append('  system:')
        # JSON values are valid YAML
        lines += [f'    {key}: {json.dumps(value)}' for key, value in radio['system'].items()]
    return text + '\n'.join(lines) + '\n'


def save_radio(path: str, radio: dict):
    with open(path) as f:
        text = set_radio(f.read(), radio)
    info = os.stat(path)
    with os.fdopen(os.open(path + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        f.write(text)
    os.chown(path + '.tmp', info.st_uid, info.st_gid)
    os.chmod(path + '.tmp', info.st_mode & 0o777)
    load_config(path + '.tmp')      # never replace it with something the node cannot read
    os.replace(path + '.tmp', path)


# -- all together -----------------------------------------------------------

def setup(path: str, restart: bool = True, ask=input) -> int:
    try:
        config = load_config(path)
        current = 2 if config.radio.mode == 'p25' else 1
        print(INTRO)
        choice = ask_valid(ask, f"Choose 1 or 2 [{current}]: ",
                           lambda t: check_number(2)(t or str(current)), "Type 1 or 2")
        if choice == 1:
            save_radio(path, {'mode': 'analog'})
            if service_installed():
                run_command('systemctl', 'disable', '--now', 'scannerintel-p25')
            print("\nThis node will receive one analog channel.")
        else:
            check_machine()
            radio = choose_system(config, ask)
            install_recorder()
            save_radio(path, radio)
            run_command('systemctl', 'enable', 'scannerintel-p25')
            print("\nThis node will receive P25. Finding the best tower takes a few minutes.")
            print("See how it is doing with: sudo scannerintel-node --test")
        if restart:
            run_command('systemctl', 'restart', 'scannerintel-node')
        return 0
    except (EOFError, KeyboardInterrupt):
        print("\n\nStopped. Nothing was changed.")
    except (SetupError, ValueError, OSError) as e:
        print(f"\n{e}")
        print("Setup did not finish.")
    return 1


def main(path: str, restart: bool) -> int:
    if os.geteuid() != 0:
        print("Run this with sudo: sudo scannerintel-node --setup")
        return 1
    sys.stdout.reconfigure(line_buffering=True)     # keeps the order right next to other commands
    return setup(path, restart)
