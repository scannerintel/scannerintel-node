"""P25 mode: follow a digital radio system and upload its calls.

Trunk Recorder does the decoding. It runs in its own service (run_p25.py), which
restarts it whenever this program writes a new config.json. Trunk Recorder leaves each
finished call in a folder, and its log says how well it receives.
"""
import csv
import glob
import hashlib
import io
import json
import os
import re
import shutil
import statistics
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, replace
from typing import Optional

from config import load_state, state_dir, update_state
from logger import get_logger

log = get_logger('p25')

LOG_FOLDER = '/run/scannerintel-p25'    # written by run_p25.py

SAMPLE_RATE = 2_400_000     # what one dongle receives at once, in Hz
REACH = 1_100_000           # usable part on each side of the centre
WINDOW = 2_150_000          # leaves room to move the centre off a channel
CENTRE_GAP = 20_000         # the dongle adds a false signal in the middle
DEFAULT_GAIN = 40
OTHER_GAINS = (25, 49)      # tried when reception is weak

# Control channel messages per second. A perfect signal gives about 40.
GOOD_RATE = 30
USABLE_RATE = 5
SURVEY_READINGS = 12        # Trunk Recorder gives one reading every 3 seconds

TICK_SECONDS = 1
HEARTBEAT_SECONDS = 60
REPORT_SECONDS = 300
STATUS_SECONDS = 30
FIRST_RECENTRE_SECONDS = 120    # then twice as long each time, up to this:
RECENTRE_SECONDS = 1800
RECORDER_START_SECONDS = 300    # a Pi 4 needs about 45 seconds, more after an update
LOST_SECONDS = 600
RETRY_SECONDS = 5
MAX_RETRY_SECONDS = 300
NO_SIGNAL_SECONDS = 300
NO_SYSTEM_SECONDS = 900
WAIT_STEP_SECONDS = 30

MAX_CALL_AGE = 14.5 * 60        # the server refuses calls older than 15 minutes
MIN_CALL_SECONDS = 1
MAX_WAITING_BYTES = 200_000_000
CALL_FILES = ('.m4a', '.wav', '.json')
DECLINED_SECONDS = 3600         # how long to stop sending a talkgroup nobody uses


# ---------------------------------------------------------------------------
# Tuning
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Plan:
    site_id: str
    site_name: str
    centre: int
    control_channels: list
    gain: float = DEFAULT_GAIN


def covers(centre: int, frequency: int) -> bool:
    return abs(frequency - centre) <= REACH


def choose_centre(required: list, weights: dict) -> int:
    """Centre that covers the required channels and the most weight of the others."""
    channels = sorted(set(required) | set(weights))
    best, best_score = None, None
    for low in channels:
        window = [f for f in channels if low <= f <= low + WINDOW]
        if not set(required) <= set(window):
            continue
        # With equal weight, the narrower window keeps channels away from the edges
        score = (sum(weights.get(f, 0) for f in window), window[0] - window[-1])
        if best is None or score > best_score:
            best, best_score = window, score
    if best is None:
        raise ValueError("the required channels are too far apart")

    middle = (best[0] + best[-1]) // 2
    for step in range(0, 9):
        for centre in (middle + step * 6250, middle - step * 6250):
            if (min(abs(centre - f) for f in best) >= CENTRE_GAP
                    and covers(centre, best[0]) and covers(centre, best[-1])):
                return centre
    return middle


def survey_plans(system: dict, voice: dict, last_site: Optional[str], gain=None) -> list:
    """What to try, in order, to find a tower that can be received here.

    One dongle often cannot cover all control channels of a tower, so a tower can
    need more than one try. `voice` holds the voice channels heard on each tower.
    """
    sites = sorted(system['sites'], key=lambda s: s['id'] != last_site)
    by_site = []
    for site in sites:
        heard = {int(f): n for f, n in voice.get(site['id'], {}).items()}
        total = sum(heard.values())
        weights = {f: 4 * n / total for f, n in heard.items()} if total else {}
        for channel in site['control_channels']:
            weights[channel] = weights.get(channel, 0) + 1
        plans, left = [], list(site['control_channels'])
        while left:
            centre = choose_centre(left[:1], weights)
            covered = [c for c in site['control_channels'] if covers(centre, c)]
            plans.append(Plan(site['id'], site['name'], centre, covered,
                              DEFAULT_GAIN if gain is None else gain))
            left = [c for c in left if c not in covered]
        by_site.append(plans)
    # Every tower's best try first
    longest = max((len(p) for p in by_site), default=0)
    return [plans[i] for i in range(longest) for plans in by_site if i < len(plans)]


# ---------------------------------------------------------------------------
# Trunk Recorder's files
# ---------------------------------------------------------------------------

def run_id(config: bytes) -> str:
    """Names the log that belongs to a config."""
    return hashlib.sha256(config).hexdigest()[:16]


def _write(path: str, data: bytes):
    with open(path + '.tmp', 'wb') as f:
        f.write(data)
    os.replace(path + '.tmp', path)


def _recorders() -> int:
    """How many calls to decode at once."""
    try:
        with open('/proc/device-tree/model') as f:
            return 3 if 'Raspberry Pi 4' in f.read() else 4
    except OSError:
        return 4


def write_recorder_config(folder: str, plan: Plan, talkgroups: list,
                          device_index: int, bias_tee: bool) -> str:
    """Write config.json if it changed, which restarts Trunk Recorder. Returns its run ID."""
    table = io.StringIO()
    writer = csv.writer(table, lineterminator='\n')
    writer.writerow(['Decimal', 'Mode', 'Description', 'Priority'])
    for tgid in sorted(tg['tgid'] for tg in talkgroups if tg['state'] == 'ignored'):
        writer.writerow([tgid, 'D', tgid, -1])      # -1: never record. All others are recorded
    listing = table.getvalue().encode()
    list_name = f'talkgroups-{run_id(listing)}.csv'

    config = json.dumps({
        'ver': 2,
        'captureDir': '/app/rec',
        'tempDir': '/dev/shm',
        'logLevel': 'info',
        'callTimeout': 3,
        'controlWarnRate': -1,      # log every reading of the decode rate
        'controlRetuneLimit': 0,    # keep trying the control channels
        'sources': [{
            'center': plan.centre,
            'rate': SAMPLE_RATE,
            'error': 0,
            'gain': plan.gain,
            'digitalRecorders': _recorders(),
            'driver': 'osmosdr',
            'device': f'rtl={device_index},buflen=65536' + (',bias=1' if bias_tee else ''),
            'autoTune': True,
        }],
        'systems': [{
            'shortName': 'p25',
            'type': 'p25',
            'modulation': 'qpsk',
            'control_channels': plan.control_channels,
            'talkgroupsFile': '/app/' + list_name,
            'recordUnknown': True,
            'compressWav': True,
            'uploadScript': 'mv -t /app/done',      # run with the .wav, .json and .m4a of a finished call
            'audioArchive': True,   # this node deletes the files itself
            'callLog': True,
            'maxDuration': 290,
        }],
    }, indent=1).encode()

    path = os.path.join(folder, 'config.json')
    try:
        with open(path, 'rb') as f:
            unchanged = f.read() == config
    except FileNotFoundError:
        unchanged = False
    if not unchanged or not os.path.exists(os.path.join(folder, list_name)):
        _write(os.path.join(folder, list_name), listing)
        _write(path, config)
    for old in glob.glob(os.path.join(folder, 'talkgroups-*.csv')):
        if os.path.basename(old) != list_name:
            os.remove(old)
    return run_id(config)


class RecorderLog:
    """New lines from the log of one run."""

    def __init__(self, run: str):
        self.path = os.path.join(LOG_FOLDER, run + '.log')
        self._inode = None
        self._position = 0
        self._rest = b''

    def read(self) -> tuple:
        """(lines, whether Trunk Recorder was started again)"""
        try:
            with open(self.path, 'rb') as f:
                info = os.fstat(f.fileno())
                restarted = self._inode is not None and (
                    info.st_ino != self._inode or info.st_size < self._position)
                if restarted:
                    self._position, self._rest = 0, b''
                self._inode = info.st_ino
                f.seek(self._position)
                data = f.read(1_000_000)
        except FileNotFoundError:
            return [], False
        self._position += len(data)
        *lines, self._rest = (self._rest + data).split(b'\n')
        return [line.decode(errors='replace') for line in lines], restarted


class Reception:
    """What Trunk Recorder's log says about the signal."""

    COLOUR = re.compile(r'\x1b\[[0-9;]*m')
    RATE = re.compile(r'freq:\s+([\d.]+) MHz\s+Control Channel Message Decode Rate:\s+(-?\d+)/sec')
    IDENTITY = re.compile(r'System ID (\w+) WACN: (\w+)')
    SKIPPED = re.compile(r'\s(\d+)C\s+TG:\s+(\d+)\s.*?Freq:\s+([\d.]+) MHz\s+'
                         r'Not Recording: (ENCRYPTED|no source covering)')

    def __init__(self):
        self.wacn = self.sysid = self.control_channel = None
        self.rates = deque(maxlen=5)
        self.readings = 0
        self.missed = Counter()         # voice channels outside the received range
        self.heard = Counter()          # talkgroups of those calls
        self.encrypted = Counter()
        self._seen = deque(maxlen=200)  # call numbers, which can appear more than once

    @property
    def rate(self) -> float:
        return statistics.median(self.rates) if self.rates else 0

    def restarted(self):
        self._seen.clear()      # call numbers start again
        self.rates.clear()
        self.readings = 0

    def feed(self, line: str):
        line = self.COLOUR.sub('', line)
        match = self.RATE.search(line)
        if match:
            self.rates.append(max(0, int(match[2])))
            self.readings += 1
            if self.rates[-1]:
                self.control_channel = round(float(match[1]) * 1e6)
            return
        match = self.IDENTITY.search(line)
        if match:
            self.sysid, self.wacn = match[1].upper(), match[2].upper()
            return
        match = self.SKIPPED.search(line)
        if match and match[1] not in self._seen:
            self._seen.append(match[1])
            talkgroup, frequency = int(match[2]), round(float(match[3]) * 1e6)
            if match[4] == 'ENCRYPTED':
                self.encrypted[talkgroup] += 1
            else:
                self.heard[talkgroup] += 1
                if frequency:
                    self.missed[frequency] += 1


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------

@dataclass
class Call:
    stem: str
    talkgroup: int
    started: float
    details: dict
    size: int = 0
    tries: int = 0


class CallBox:
    """Finished calls: counts them, uploads the wanted ones and deletes them all."""

    def __init__(self, folder: str, uploader):
        self.folder = os.path.join(folder, 'rec')       # where Trunk Recorder works
        self.done = os.path.join(folder, 'done')        # where it moves each finished call
        os.makedirs(self.done, exist_ok=True)
        self.uploader = uploader
        self.ignored = set()        # talkgroups an admin does not want
        self.declined = {}          # talkgroup: until when the server does not want it
        self.heard = Counter()
        self.encrypted = Counter()
        self.voice = Counter()      # voice channels of the recorded calls
        self.waiting = {}           # stem: Call
        self.sent = 0
        self.hold_until = 0
        self.max_bytes = MAX_WAITING_BYTES
        self._delay = 0
        self._next_tidy = 0

    def collect(self):
        """Look for new calls.

        Trunk Recorder makes the audio after the details. When both are ready it moves
        them to the "done" folder, the .m4a last. Encrypted calls have no audio, so
        their details stay where they were written.
        """
        for name in os.listdir(self.done):
            stem = os.path.join(self.done, name[:-4])
            if name.endswith('.m4a') and stem not in self.waiting:
                self._take(stem)
        for folder, _, names in os.walk(self.folder):
            for name in names:
                if name.endswith('.json'):
                    self._take(os.path.join(folder, name[:-5]), finished=False)
        # Without a connection, the oldest calls go first
        waiting = sorted(self.waiting.values(), key=lambda c: c.started)
        total, dropped = sum(c.size for c in waiting), 0
        while total > self.max_bytes:
            call = waiting.pop(0)
            total -= call.size
            dropped += 1
            self._delete(call.stem)
        if dropped:
            log.warning("Too many calls are waiting, dropped the oldest", dropped=dropped)
        if time.monotonic() > self._next_tidy:
            self._next_tidy = time.monotonic() + 3600
            self._tidy()

    def _take(self, stem: str, finished: bool = True):
        try:
            with open(stem + '.json') as f:
                info = json.load(f)
            talkgroup = int(info['talkgroup'])
            started = info['start_time_ms'] / 1000
            length = info['call_length_ms'] / 1000
            encrypted = bool(info.get('encrypted'))
            details = {
                'tgid': talkgroup,
                'started_at': started,
                'duration_secs': length,
                'frequency_hz': int(info['freq']),
                'encrypted': encrypted,
                'radios': [{'id': s.get('src') or 0, 'name': s.get('tag_ota') or s.get('tag') or ''}
                           for s in info.get('srcList', [])],
            }
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            if self._age(stem + '.json') > 60:      # not just half written
                log.warning("Unreadable call details", file=os.path.basename(stem), error=str(e))
                self._delete(stem)
            return

        if encrypted:
            self.encrypted[talkgroup] += 1
            return self._delete(stem)
        if not finished:
            return      # its audio is still being made
        self.heard[talkgroup] += 1
        self.voice[details['frequency_hz']] += 1
        if length < MIN_CALL_SECONDS or not self._wanted(talkgroup):
            return self._delete(stem)
        size = sum(os.path.getsize(stem + ext) for ext in CALL_FILES if os.path.exists(stem + ext))
        self.waiting[stem] = Call(stem, talkgroup, started, details, size)

    def send(self, limit: int = 5) -> Optional[str]:
        """Upload waiting calls, oldest first, but those that failed before go last.

        Returns 'reregister' if the key is no longer valid.
        """
        if time.monotonic() < self.hold_until:
            return None
        for call in sorted(self.waiting.values(), key=lambda c: (c.tries, c.started)):
            if time.time() - call.started > MAX_CALL_AGE or not self._wanted(call.talkgroup):
                self._delete(call.stem)
                continue
            if limit == 0:
                return None
            limit -= 1
            status, reply = self.uploader.upload_call(call.details, call.stem + '.m4a')
            if status in (401, 409):
                return 'reregister'
            if status is None or status == 404 or status == 429 or status >= 500:
                # Doubled each time, except when the server only asks to slow down
                self._delay = 2 if status == 429 else min(max(10, self._delay * 2), 120)
                self.hold_until = time.monotonic() + self._delay
                if status != 429:
                    call.tries += 1
                    log.warning("Call upload failed, will try again", status=status,
                                error=reply.get('message'), waiting=len(self.waiting))
                return None
            self._delay = 0
            if status != 200:
                log.warning("Server refused a call", status=status, error=reply.get('message'))
            elif reply.get('status') == 'ignored':
                self.declined[call.talkgroup] = time.monotonic() + DECLINED_SECONDS
            else:
                self.sent += 1
            self._delete(call.stem)
        return None

    def clear(self):
        """Forget every call, for example because it is from the wrong system."""
        self.waiting.clear()
        shutil.rmtree(self.folder, ignore_errors=True)
        for name in os.listdir(self.done):
            self._remove(os.path.join(self.done, name))

    def _wanted(self, talkgroup: int) -> bool:
        return talkgroup not in self.ignored and self.declined.get(talkgroup, 0) < time.monotonic()

    def _delete(self, stem: str):
        self.waiting.pop(stem, None)
        for ext in CALL_FILES:
            self._remove(stem + ext)

    @staticmethod
    def _remove(path: str):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    @staticmethod
    def _age(path: str) -> float:
        try:
            return time.time() - os.path.getmtime(path)
        except OSError:
            return 0

    def _tidy(self):
        """Remove what is left of calls that failed, and the folders of earlier days."""
        for name in os.listdir(self.done):
            path = os.path.join(self.done, name)
            if os.path.splitext(path)[0] not in self.waiting and self._age(path) > 3600:
                self._remove(path)
        for folder, _, names in os.walk(self.folder, topdown=False):
            for name in names:
                if self._age(os.path.join(folder, name)) > 3600:
                    self._remove(os.path.join(folder, name))
            if folder != self.folder and self._age(folder) > 86400:
                try:
                    os.rmdir(folder)
                except OSError:
                    pass    # not empty


# ---------------------------------------------------------------------------
# Status, for `scannerintel-node --test` and the setup
# ---------------------------------------------------------------------------

def _status_path() -> str:
    return os.path.join(state_dir(), 'p25_status.json')


def load_status() -> dict:
    try:
        with open(_status_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def low_voltage() -> bool:
    """Whether the Pi's power supply is too weak at this moment."""
    for name in glob.glob('/sys/class/hwmon/hwmon*/name'):
        try:
            with open(name) as f:
                if f.read().strip() != 'rpi_volt':
                    continue
            with open(os.path.join(os.path.dirname(name), 'in0_lcrit_alarm')) as f:
                return f.read().strip() == '1'
        except OSError:
            pass
    return False


# ---------------------------------------------------------------------------
# The node
# ---------------------------------------------------------------------------

class Leave(Exception):
    """Ends reception. `problem` is worded for the person running the node."""

    def __init__(self, reason: str, problem: str = ''):
        super().__init__(problem or reason)
        self.reason = reason
        self.problem = problem


class P25Node:
    def __init__(self, config, uploader, fingerprint: str, stop: threading.Event):
        self.config = config
        self.uploader = uploader
        self.fingerprint = fingerprint
        self.stop = stop
        self.folder = os.path.join(state_dir(), 'p25')
        os.makedirs(self.folder, exist_ok=True)
        self.calls = CallBox(self.folder, uploader)
        self.calls.clear()      # they could be from a system chosen earlier
        self.system = None
        self.plan = None
        self.run_name = None
        self.recorder_log = None
        self.reception = Reception()
        self.problem = ''
        self.voice = {site: Counter({int(f): n for f, n in heard.items()})
                      for site, heard in load_state().get('p25_voice', {}).items()}
        self.low_voltage_at = None
        self.last_line = self.last_signal = time.monotonic()
        self.next_heartbeat = self.next_report = self.next_status = 0
        self.next_recentre = 0

    def run(self):
        delay = RETRY_SECONDS
        while not self.stop.is_set():
            try:
                state = self._register()
            except Exception as e:
                log.warning("Registration failed, retrying", delay=delay, error=str(e))
                self._set_problem(f"Could not register with the server: {e}")
                self._wait(delay, keep_calls=self.system is not None)
                delay = min(delay * 2, MAX_RETRY_SECONDS)
                continue
            delay = RETRY_SECONDS
            if not state.radio_system:
                problem = state.radio_system_error or "The server did not assign a radio system"
                log.error("No radio system", error=problem)
                self._set_problem(problem)
                self._wait(NO_SYSTEM_SECONDS)
                continue
            try:
                self._use_system(state.radio_system)
                self._receive()
            except Leave as why:
                if why.reason in ('stopped', 'reregister', 'survey'):
                    continue
                log.error("Not receiving", reason=why.reason, problem=why.problem)
                self.plan = None
                self._set_problem(why.problem)
                self._report()
                self._wait(NO_SIGNAL_SECONDS)
        self._save_voice()

    def _wait(self, seconds: float, keep_calls: bool = False):
        """Wait without letting calls fill the disk, because Trunk Recorder goes on recording."""
        end = time.monotonic() + seconds
        while not self.stop.is_set():
            if keep_calls:
                self.calls.collect()
            else:
                self.calls.clear()
            left = end - time.monotonic()
            if left <= 0:
                return
            self.stop.wait(min(left, WAIT_STEP_SECONDS))

    # -- server -----------------------------------------------------------

    def _register(self):
        radio, chosen = {'mode': 'p25'}, self.config.radio
        saved = load_state().get('p25_system') or {}
        if chosen.system_id:
            radio['radio_system_id'] = chosen.system_id
        elif saved.get('typed') == chosen.system:
            radio['radio_system_id'] = saved['id']      # already added, maybe corrected since
        else:
            radio['radio_system'] = chosen.system
        location = self.config.node.location
        state = self.uploader.register(
            hardware_fingerprint=self.fingerprint, email=self.config.email,
            lat=location.lat, lon=location.lon, description=location.description, radio=radio)
        log.info("Node registered", device_id=state.device_id)
        if state.radio_system and 'radio_system' in radio:
            self._save(p25_system={'typed': chosen.system, 'id': state.radio_system['id']})
        return state

    def _use_system(self, system: dict):
        """Take over the system, which can have changed while this node was running."""
        if not any(s['control_channels'] for s in system['sites']):
            raise Leave('no_towers', f"{system['name']} has no control channels yet")
        towers = [{s['id']: s['control_channels'] for s in known['sites']} if known else None
                  for known in (self.system, system)]
        moved = towers[0] != towers[1]
        if self.system and self.system['id'] != system['id']:
            self.calls.clear()
        self.system = system
        self.calls.ignored = {t['tgid'] for t in system['talkgroups'] if t['state'] == 'ignored'}
        self.calls.declined.clear()
        if moved:
            self.plan = None

    def _heartbeat(self):
        self.uploader.heartbeat()
        version = self.uploader.radio_system_version
        if version and version != self.system['version']:
            system = self.uploader.fetch_radio_system()
            if system:
                log.info("Radio system settings changed", version=version)
                self._use_system(system)
                if self.plan is None:
                    raise Leave('survey')

    def _report(self):
        """Tell the server what was heard. Counts are kept until it has them."""
        heard, encrypted = self.calls.heard, self.calls.encrypted
        talkgroups = sorted(set(heard) | set(encrypted))[:500]
        entries = [{'tgid': t, 'calls': heard[t], 'encrypted': encrypted[t]} for t in talkgroups]
        plan, right = self.plan, self._right_system()
        status, reply = self.uploader.report_talkgroups({
            'wacn': self.reception.wacn if right else '',
            'sysid': self.reception.sysid if right else '',
            'site_id': plan.site_id if plan else '',
            'decode_rate': self.reception.rate if plan else 0,
            'unreachable': self._unreachable(),
            'low_voltage': self._low_voltage(),
            'heard': entries,
        })
        if status == 200:
            for entry in entries:
                del heard[entry['tgid']], encrypted[entry['tgid']]
        elif status == 401 or (status == 409 and reply.get('error') == 'no_radio_system'):
            raise Leave('reregister')
        else:
            log.warning("Report failed", status=status, error=reply.get('message'))

    # -- reception --------------------------------------------------------

    def _start(self, plan: Plan):
        """Have Trunk Recorder use this plan, unless it already does."""
        self.plan = plan
        run = write_recorder_config(self.folder, plan, self.system['talkgroups'],
                                    self.config.node.device_index, self.config.node.bias_tee)
        if run != self.run_name:
            self.run_name = run
            self.recorder_log = RecorderLog(run)
            self.reception = Reception()
            self.last_line = self.last_signal = time.monotonic()

    def _right_system(self) -> Optional[bool]:
        """Whether the received system is the chosen one. None: not known yet."""
        if not self.reception.sysid:
            return None
        wanted = (self.system.get('wacn'), self.system.get('sysid'))
        return not all(wanted) or wanted == (self.reception.wacn, self.reception.sysid)

    def _tick(self):
        """One second of work."""
        if self.stop.wait(TICK_SECONDS):
            raise Leave('stopped')
        now = time.monotonic()

        lines, restarted = self.recorder_log.read()
        if restarted:
            self.reception.restarted()
        for line in lines:
            self.reception.feed(line)
        if lines:
            self.last_line = now
        elif now - self.last_line > RECORDER_START_SECONDS:
            raise Leave('recorder', "Trunk Recorder is not running. "
                                    "Look at: sudo journalctl -u scannerintel-p25 -n 50")
        if self.reception.rate >= 1:
            self.last_signal = now

        self.calls.collect()
        voice = self.voice.setdefault(self.plan.site_id, Counter())
        for source, target in ((self.calls.voice, voice), (self.reception.missed, voice),
                               (self.reception.heard, self.calls.heard),
                               (self.reception.encrypted, self.calls.encrypted)):
            target.update(source)
            source.clear()

        if self._right_system() and self.calls.send() == 'reregister':
            raise Leave('reregister')
        if now >= self.next_heartbeat:
            self.next_heartbeat = now + HEARTBEAT_SECONDS
            self._heartbeat()

    def _try(self, plan: Plan) -> float:
        """Receive with this plan for a while and return the decode rate."""
        self._start(plan)
        while True:
            self._tick()
            reception = self.reception
            if self._right_system() is False:
                return 0
            enough = reception.readings >= SURVEY_READINGS
            if enough or (len(reception.rates) == 5 and reception.rate >= GOOD_RATE):
                log.info("Tried tower", tower=plan.site_name, gain=plan.gain, decode_rate=reception.rate,
                         centre_mhz=plan.centre / 1e6)
                return reception.rate

    def _survey(self):
        """Find the tower that comes in best and start receiving it."""
        state = load_state()
        last_channel = state.get('p25_control')
        system = {'sites': [
            {**s, 'control_channels': sorted(s['control_channels'], key=lambda c: c != last_channel)}
            for s in self.system['sites'] if s['control_channels']]}
        if not self.problem:
            self._set_problem('Looking for a tower. This takes a few minutes')
        best, best_rate, other = None, 0, None
        for plan in survey_plans(system, self.voice, state.get('p25_site'), self.config.node.fixed_gain):
            rate = self._try(plan)
            if self._right_system() is False:
                other = f"{self.reception.wacn}-{self.reception.sysid}"
                self.calls.clear()
            elif rate > best_rate:
                best, best_rate = plan, rate
            if best_rate >= GOOD_RATE:
                break

        if best_rate < USABLE_RATE:
            if other:
                raise Leave('wrong_system', f"The signal here is from a different radio system ({other}) "
                                            f"than {self.system['name']}. Run the setup again")
            raise Leave('no_signal', f"No tower of {self.system['name']} can be received. "
                                     "Check the antenna, or put it higher or outside")
        if best_rate < GOOD_RATE and self.config.node.fixed_gain is None:
            for gain in OTHER_GAINS:
                plan = replace(best, gain=gain)
                rate = self._try(plan)
                if rate > best_rate:
                    best, best_rate = plan, rate
        self._start(best)
        log.info("Receiving", system=self.system['name'], tower=best.site_name, decode_rate=best_rate,
                 centre_mhz=best.centre / 1e6, gain=best.gain)
        self._save(p25_site=best.site_id, p25_control=self.reception.control_channel or last_channel)
        self.problem = ''
        self.next_status = 0

    def _receive(self):
        if self.plan is None:
            self._survey()
        recentre_wait = FIRST_RECENTRE_SECONDS
        self.next_recentre = time.monotonic() + recentre_wait
        while True:
            self._tick()
            now = time.monotonic()
            if self._right_system() is False:
                self.calls.clear()
                raise Leave('wrong_system', "The received radio system changed")
            if now - self.last_signal > LOST_SECONDS:
                self.plan = None
                raise Leave('survey')
            if now >= self.next_report:
                self.next_report = now + REPORT_SECONDS
                self._report()
            if now >= self.next_status:
                self.next_status = now + STATUS_SECONDS
                self._save_status()
            if now >= self.next_recentre:
                recentre_wait = min(recentre_wait * 2, RECENTRE_SECONDS)
                self.next_recentre = now + recentre_wait
                self._save_voice()
                self._recentre()
                self._start(self.plan)      # restarts it only if other talkgroups are ignored now

    def _recentre(self):
        """Move the received range if that covers clearly more of the calls."""
        voice = self.voice.get(self.plan.site_id, {})
        total, channel = sum(voice.values()), self.reception.control_channel
        covered = sum(n for f, n in voice.items() if covers(self.plan.centre, f))
        # A few calls are enough to go by when it misses all of them
        if not channel or total < (20 if covered else 5):
            return
        site = next(s for s in self.system['sites'] if s['id'] == self.plan.site_id)
        # A little weight for the control channels, which take turns
        weights = {c: total / 100 for c in site['control_channels']}
        for frequency, count in voice.items():
            weights[frequency] = weights.get(frequency, 0) + count
        centre = choose_centre([channel], weights)
        gained = sum(n for f, n in voice.items() if covers(centre, f)) - covered
        if gained >= total / 10:
            log.info("Moving to cover more calls", centre_mhz=centre / 1e6,
                     more_calls=f"{100 * gained // total}%")
            self._start(replace(self.plan, centre=centre, control_channels=[
                c for c in site['control_channels'] if covers(centre, c)]))

    def _unreachable(self) -> list:
        if not self.plan:
            return []
        voice = self.voice.get(self.plan.site_id, {})
        return sorted(f for f, n in voice.items() if n >= 3 and not covers(self.plan.centre, f))[:100]

    def _low_voltage(self) -> bool:
        """Whether the power supply was too weak in the last day."""
        if low_voltage():
            if self.low_voltage_at is None:
                log.warning("The Raspberry Pi reports low voltage. Use its official power supply")
            self.low_voltage_at = time.monotonic()
        return self.low_voltage_at is not None and time.monotonic() - self.low_voltage_at < 86400

    # -- saved state ------------------------------------------------------

    def _save(self, **values):
        try:
            update_state(**values)
        except OSError as e:
            log.warning("Could not save node state", error=str(e))

    def _save_voice(self):
        for heard in self.voice.values():
            if sum(heard.values()) > 20000:     # let old habits fade
                for frequency in list(heard):
                    heard[frequency] //= 2
        self._save(p25_voice={site: {str(f): n for f, n in heard.most_common(100) if n}
                              for site, heard in self.voice.items()})

    def _set_problem(self, problem: str):
        self.problem = problem
        self._save_status()

    def _save_status(self):
        status = {
            'system': self.system['name'] if self.system else '',
            'tower': self.plan.site_name if self.plan else '',
            'decode_rate': self.reception.rate if self.plan else 0,
            'calls_sent': self.calls.sent,
            'low_voltage': self._low_voltage(),
            'problem': self.problem,
            'updated': int(time.time()),
        }
        try:
            _write(_status_path(), json.dumps(status).encode())
        except OSError as e:
            log.warning("Could not save status", error=str(e))


def run(config, uploader, fingerprint: str, stop: threading.Event):
    P25Node(config, uploader, fingerprint, stop).run()
