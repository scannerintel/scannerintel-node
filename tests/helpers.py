"""Shared test tools: a stand-in for rtl_fm and a stand-in for the ScannerIntel API."""
import json
import os
import re
import stat
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'node'))

# Behaves like rtl_fm: logs its arguments, then writes audio in real time.
# FAKE_RTL picks what it does:
#   tone         continuous audio
#   squelched    prints nothing (squelch closed), like rtl_fm on a quiet channel
#   unplugged    a second of audio, then the message librtlsdr prints when the
#                dongle disappears, then hangs (older rtl_fm versions never exit)
#   exit         a second of audio, then exits with an error
#   busy         exits straight away because the radio cannot be opened
# In raw mode it writes I/Q noise at the level given by FAKE_NOISE, with
# FAKE_CARRIER_HZ marking one frequency that has a strong constant signal.
FAKE_RTL_FM = r'''#!/usr/bin/env python3
import array, os, random, sys, time
args = sys.argv[1:]
with open(os.environ['FAKE_RTL_LOG'], 'a') as f:
    f.write(' '.join(args) + '\n')
def opt(name, default=None):
    return args[args.index(name) + 1] if name in args else default
mode = os.environ.get('FAKE_RTL', 'tone')
rate = int(opt('-s'))
out = sys.stdout.buffer
if mode == 'busy':
    sys.stderr.write('usb_claim_interface error -6\nFailed to open rtlsdr device #0.\n')
    sys.exit(1)
if opt('-M') == 'raw':
    gain = float(opt('-g', 0))
    base = float(os.environ.get('FAKE_NOISE', 5))
    level = (base ** 2 + (base * 10 ** ((gain - 25) / 20.0)) ** 2) ** 0.5
    if opt('-f') == os.environ.get('FAKE_CARRIER_HZ'):
        level *= 40
    rnd = random.Random(1)
    # rtl_fm leaves a constant offset on every raw sample; real noise sits on top
    block = array.array('h', [int(31.5 + rnd.gauss(0, level)) for _ in range(rate // 5)])
    try:
        while True:
            out.write(block.tobytes()); out.flush(); time.sleep(0.02)
    except BrokenPipeError:
        sys.exit(0)
start = time.time(); sent = 0
tone = array.array('h', [6000 if (i // 20) % 2 else -6000 for i in range(rate // 10)]).tobytes()
try:
    while True:
        elapsed = time.time() - start
        if mode in ('unplugged', 'exit') and elapsed > 1:
            if mode == 'exit':
                sys.stderr.write('Device error detected, async read returned: -5\n')
                sys.exit(1)
            sys.stderr.write('cb transfer status: 5, canceling...\n'); sys.stderr.flush()
            time.sleep(600)
        if mode != 'squelched':
            out.write(tone); out.flush()
        sent += 1
        time.sleep(max(0, start + sent * 0.1 - time.time()))
except (BrokenPipeError, KeyboardInterrupt):
    pass
'''


class FakeRadio:
    """Puts the fake rtl_fm first on PATH and gives the node a private state folder."""

    def __init__(self, mode='tone', **env):
        self.dir = tempfile.mkdtemp(prefix='sis-test-')
        path = os.path.join(self.dir, 'rtl_fm')
        with open(path, 'w') as f:
            f.write(FAKE_RTL_FM)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        self.log = os.path.join(self.dir, 'rtl.log')
        self.state = os.path.join(self.dir, 'state')
        os.mkdir(self.state)
        self.env = {
            'PATH': self.dir + os.pathsep + os.environ['PATH'],
            'FAKE_RTL': mode, 'FAKE_RTL_LOG': self.log,
            'STATE_DIRECTORY': self.state,
        }
        self.env.update({k: str(v) for k, v in env.items()})

    def __enter__(self):
        self._old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        return self

    def __exit__(self, *exc):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def commands(self):
        try:
            with open(self.log) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []


class FakeServer:
    """Accepts registrations, heartbeats, logs and segments like the real API."""

    def __init__(self):
        self.registrations = 0
        self.segments = []          # (duration_ms, bytes)
        self.fail_next = []         # status codes to return for coming segment uploads
        self.fail_register = 0      # how many registrations to refuse first
        self.facility = {'frequency_hz': 118975000, 'stream_key': 'abc-123',
                         'modulation': 'am', 'facility_name': 'CVG Tower'}
        # P25
        self.radio_system = None    # what P25 nodes are assigned
        self.system_list = []       # what the setup can choose from
        self.gets = []
        self.requests = []          # bodies of the registrations
        self.calls = []             # (details, file name, audio)
        self.call_answers = {}      # talkgroup: status, 'queued' for all others
        self.fail_calls = []        # status codes to return for coming calls
        self.reports = []
        self.report_status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.gets.append(self.path)
                self.answer(200, {'radio_systems': outer.system_list} if 'radio-systems' in self.path
                            else outer.radio_system)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                status, reply = 200, {'ok': True}
                if self.path.endswith('/heartbeat') and outer.radio_system:
                    reply['radio_system_version'] = outer.radio_system['version']
                elif self.path.endswith('/talkgroups'):
                    status = outer.report_status
                    if status == 200:
                        outer.reports.append(json.loads(body))
                elif self.path.endswith('/ingest/call'):
                    if outer.fail_calls:
                        status, reply = outer.fail_calls.pop(0), {'error': 'test', 'message': 'test'}
                    else:
                        details = json.loads(re.search(rb'name="call"\r\n\r\n(.*?)\r\n--', body, re.S).group(1))
                        part = re.search(rb'filename="([^"]+)".*?\r\n\r\n(.*)\r\n--', body, re.S)
                        outer.calls.append((details, part.group(1).decode(), part.group(2)))
                        reply = {'received': True,
                                 'status': outer.call_answers.get(details['tgid'], 'queued')}
                elif self.path.endswith('/register'):
                    outer.registrations += 1
                    outer.requests.append(json.loads(body))
                    if outer.fail_register:
                        outer.fail_register -= 1
                        status = 503
                    else:
                        reply = {'device_id': 'node_1', 'api_key': 'key%d' % outer.registrations,
                                 'assigned_facility': outer.facility}
                        if outer.requests[-1].get('mode') == 'p25':
                            del reply['assigned_facility']
                            reply['radio_system'] = outer.radio_system
                elif self.path.endswith('/segment'):
                    if outer.fail_next:
                        status = outer.fail_next.pop(0)
                    else:
                        ms = int(re.search(rb'name="duration_ms"\r\n\r\n(\d+)', body).group(1))
                        start = body.find(b'video/mp2t\r\n\r\n') + 14
                        outer.segments.append((ms, body[start:body.rfind(b'\r\n--')]))
                self.answer(status, reply)

            def answer(self, status, reply):
                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d' % self._http.server_port

    def __enter__(self):
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._http.shutdown()
        self._http.server_close()
