import json
import os
from dataclasses import dataclass, field
from typing import Optional

import yaml

VERSION = '1.2.0'

# Channel width and audio rate used by rtl_fm. 16 kHz fits one narrowband FM or
# airband AM channel and is also the rate the server transcribes at. Calibration
# and streaming must use the same value or the squelch level means nothing.
SAMPLE_RATE = 16000

CONFIG_PATHS = [
    './config.yml',
    os.path.expanduser('~/.scannerintel/config.yml'),
    '/etc/scannerintel/config.yml',
]


@dataclass
class LocationConfig:
    lat: Optional[float] = None
    lon: Optional[float] = None
    description: Optional[str] = None


@dataclass
class NodeConfig:
    device_index: int = 0
    bias_tee: bool = False
    fixed_gain: Optional[float] = None      # None = calibrate automatically
    fixed_squelch: Optional[int] = None     # None = calibrate, 0 = always open
    location: LocationConfig = field(default_factory=LocationConfig)


@dataclass
class ServerConfig:
    url: str = 'https://api.scannerintel.com'


@dataclass
class RadioConfig:
    mode: str = 'analog'                # or 'p25'
    system_id: Optional[str] = None     # a radio system the server knows
    system: Optional[dict] = None       # or one typed in during setup


@dataclass
class Config:
    server: ServerConfig
    node: NodeConfig
    email: Optional[str] = None
    radio: RadioConfig = field(default_factory=RadioConfig)


def load_radio(raw: dict) -> RadioConfig:
    """The radio section. Configs from before P25 have none and are analog."""
    if not isinstance(raw, dict):
        raise ValueError("radio must be a section with a mode")
    mode = str(raw.get('mode') or 'analog').lower()
    if mode == 'analog':
        return RadioConfig()
    if mode != 'p25':
        raise ValueError("radio.mode must be analog or p25")
    if raw.get('system_id'):
        return RadioConfig(mode, system_id=str(raw['system_id']))
    system = raw.get('system')
    try:
        return RadioConfig(mode, system={
            'name': str(system['name']),
            'county': str(system.get('county') or ''),
            'state': str(system['state']),
            'control_channels': [round(float(mhz) * 1e6) for mhz in system['control_channels']],
        })
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("radio needs a system_id, or a system with name, state and control_channels "
                         "in MHz. Run: sudo scannerintel-node --setup") from None


def load_config(path: Optional[str] = None) -> Config:
    config_path = path
    if not config_path:
        for p in CONFIG_PATHS:
            if os.path.exists(p):
                config_path = p
                break

    if not config_path or not os.path.exists(config_path):
        raise FileNotFoundError(
            "No config file found. Copy config.example.yml to config.yml "
            "and fill in your details."
        )

    with open(config_path) as f:
        raw = yaml.safe_load(f) or {}

    srv = raw.get('server') or {}
    server = ServerConfig(
        url=srv.get('url', 'https://api.scannerintel.com'),
    )

    n = raw.get('node') or {}
    loc = n.get('location') or {}
    node = NodeConfig(
        device_index=n.get('device_index', 0),
        bias_tee=bool(n.get('bias_tee', False)),
        fixed_gain=n.get('fixed_gain'),
        fixed_squelch=n.get('fixed_squelch'),
        location=LocationConfig(
            lat=loc.get('lat'),
            lon=loc.get('lon'),
            description=loc.get('description'),
        ),
    )

    if not isinstance(node.device_index, int) or node.device_index < 0:
        raise ValueError("node.device_index must be a non-negative integer")

    if node.fixed_gain is not None and (
            not isinstance(node.fixed_gain, (int, float)) or not 0 <= node.fixed_gain <= 50):
        raise ValueError("node.fixed_gain must be a number between 0 and 50")

    if node.fixed_squelch is not None and (
            not isinstance(node.fixed_squelch, int) or node.fixed_squelch < 0):
        raise ValueError("node.fixed_squelch must be 0 or a positive whole number")

    if not server.url.startswith('https://'):
        raise ValueError("server.url must use HTTPS")

    email = raw.get('email')
    if email is not None and not isinstance(email, str):
        raise ValueError("email must be a string")

    return Config(server=server, node=node, email=email, radio=load_radio(raw.get('radio') or {}))


# ---------------------------------------------------------------------------
# Saved state (node ID, key and calibration)
# ---------------------------------------------------------------------------

def state_dir() -> str:
    """Folder for saved state: the service's own folder if we can write to it."""
    for path in (os.environ.get('STATE_DIRECTORY'), '/var/lib/scannerintel'):
        if path and os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK):
            return path
    return os.path.expanduser('~/.scannerintel')


def load_state() -> dict:
    try:
        with open(os.path.join(state_dir(), 'state.json')) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def update_state(**values):
    """Merge values into state.json, leaving everything else in it alone."""
    folder = state_dir()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    state = load_state()
    state.update(values)

    path = os.path.join(folder, 'state.json')
    tmp = path + '.tmp'
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        json.dump(state, f)
    if os.geteuid() == 0:
        # Run by hand with sudo: keep the file readable by the service user
        owner = os.stat(folder)
        os.chown(tmp, owner.st_uid, owner.st_gid)
    os.replace(tmp, path)
