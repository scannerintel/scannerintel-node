#!/usr/bin/env python3
"""Runs Trunk Recorder for P25 mode. Started by the scannerintel-p25 service.

The node (p25.py) writes Trunk Recorder's config. This program starts Trunk Recorder with
it, and starts it again when the config changes, when the dongle was unplugged or when it
stops working. Starting containers takes root, which is why this is not part of the node.
The container has no network and sees only the one dongle the node uses.
"""
import collections
import ctypes
import glob
import json
import os
import pwd
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from p25 import LOG_FOLDER, run_id

IMAGE = ('robotastic/trunk-recorder:5.2.2'
         '@sha256:c10a2e9a8d710d9db804702779388f87e13b9d834dacbec3caa9a01c31757d48')
NAME = 'scannerintel-p25'
FOLDER = '/var/lib/scannerintel/p25'

POLL_SECONDS = 1
RETRY_SECONDS = 10
QUIET_SECONDS = 180         # it normally logs every 3 seconds, after a start of up to a minute
MAX_LOG_BYTES = 5_000_000   # the log is kept in memory

# Dongles that librtlsdr knows. Its numbering counts only these.
DONGLES = {
    0x0bda: (0x2832, 0x2838),
    0x0413: (0x6680, 0x6f0f),
    0x0458: (0x707f,),
    0x0ccd: (0x00a9, 0x00b3, 0x00b4, 0x00b5, 0x00b7, 0x00b8, 0x00b9, 0x00c0, 0x00c6, 0x00d3, 0x00d7, 0x00e0),
    0x1554: (0x5020,),
    0x15f4: (0x0131, 0x0133),
    0x185b: (0x0620, 0x0650, 0x0680),
    0x1b80: (0xd393, 0xd394, 0xd395, 0xd397, 0xd398, 0xd39d, 0xd3a4, 0xd3a8, 0xd3af, 0xd3b0),
    0x1d19: (0x1101, 0x1102, 0x1103, 0x1104),
    0x1f4d: (0xa803, 0xb803, 0xc803, 0xd286, 0xd803),
}


def say(text: str):
    print(text, flush=True)


class _DeviceDescriptor(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint16 if name in ('usb', 'vendor', 'product', 'release') else ctypes.c_uint8)
                for name in ('length', 'type', 'usb', 'class_', 'subclass', 'protocol', 'packet_size',
                             'vendor', 'product', 'release', 'manufacturer', 'product_name', 'serial',
                             'configurations')]


def find_dongle(index: int) -> Optional[str]:
    """Device file of the dongle with this number, counted the way librtlsdr does."""
    usb = ctypes.CDLL('libusb-1.0.so.0')
    pointer = ctypes.c_void_p
    usb.libusb_get_device_list.argtypes = [pointer, ctypes.POINTER(ctypes.POINTER(pointer))]
    usb.libusb_get_device_list.restype = ctypes.c_ssize_t
    usb.libusb_get_device_descriptor.argtypes = [pointer, ctypes.POINTER(_DeviceDescriptor)]
    usb.libusb_free_device_list.argtypes = [ctypes.POINTER(pointer), ctypes.c_int]
    for name in ('libusb_get_bus_number', 'libusb_get_device_address'):
        getattr(usb, name).argtypes = [pointer]
        getattr(usb, name).restype = ctypes.c_uint8
    usb.libusb_exit.argtypes = [pointer]

    context = pointer()
    if usb.libusb_init(ctypes.byref(context)) != 0:
        return None
    found = []
    try:
        devices = ctypes.POINTER(pointer)()
        count = usb.libusb_get_device_list(context, ctypes.byref(devices))
        if count < 0:
            return None
        for i in range(count):
            info = _DeviceDescriptor()
            if (usb.libusb_get_device_descriptor(devices[i], ctypes.byref(info)) == 0
                    and info.product in DONGLES.get(info.vendor, ())):
                found.append('/dev/bus/usb/%03d/%03d' % (usb.libusb_get_bus_number(devices[i]),
                                                         usb.libusb_get_device_address(devices[i])))
        usb.libusb_free_device_list(devices, 1)
    finally:
        usb.libusb_exit(context)
    return found[index] if index < len(found) else None


def node_user() -> tuple:
    """The node's user, so that it can delete the calls the container writes."""
    user = pwd.getpwnam('scannerintel')
    return user.pw_uid, user.pw_gid


def docker_command(folder: str, dongle: str) -> list:
    uid, gid = node_user()
    return ['docker', 'run', '--rm', '--name', NAME,
            '--network', 'none', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--user', f'{uid}:{gid}', '--group-add', str(os.stat(dongle).st_gid), '--env', 'HOME=/tmp',
            '--device', dongle, '--shm-size', '128m', '-v', f'{folder}:/app', '--workdir', '/app',
            '--log-driver', 'none', '--stop-signal', 'SIGINT',
            IMAGE, 'trunk-recorder', '--config=/app/config.json']


def stop_container():
    subprocess.run(['docker', 'stop', '-t', '8', NAME], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def read_config(folder: str) -> Optional[bytes]:
    try:
        with open(os.path.join(folder, 'config.json'), 'rb') as f:
            return f.read()
    except FileNotFoundError:
        return None


class OutputLog(threading.Thread):
    """Saves Trunk Recorder's output where the node reads it."""

    def __init__(self, path: str, output):
        super().__init__(daemon=True)
        self.path = path
        self.output = output
        self.last_line = time.monotonic()
        self.tail = collections.deque(maxlen=8)

    def _new_file(self):
        # The node notices a restart by the file's inode number. The old file is still
        # there when the new one is made, so they cannot get the same number.
        f = open(self.path + '.new', 'wb', buffering=0)
        os.replace(self.path + '.new', self.path)
        return f

    def run(self):
        f, size = self._new_file(), 0
        try:
            for line in self.output:
                self.last_line = time.monotonic()
                self.tail.append(line.decode(errors='replace').rstrip())
                if size > MAX_LOG_BYTES:
                    f.close()
                    f, size = self._new_file(), 0
                f.write(line)
                size += len(line)
        except (OSError, ValueError) as e:
            say(f'Could not save the log: {e}')
        finally:
            f.close()


def run_once(folder: str, log_folder: str, config: bytes, dongle: str, stop: threading.Event) -> str:
    """Run Trunk Recorder until something ends it. Returns the reason, '' for new settings."""
    process = subprocess.Popen(docker_command(folder, dongle), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    log = OutputLog(os.path.join(log_folder, run_id(config) + '.log'), process.stdout)
    log.start()
    try:
        while not stop.wait(POLL_SECONDS):
            if process.poll() is not None:
                log.join(5)
                return '\n  '.join([f'Trunk Recorder ended with code {process.returncode}:', *log.tail])
            if read_config(folder) != config:
                return ''
            if not os.path.exists(dongle):
                return 'The dongle was unplugged'
            if time.monotonic() - log.last_line > QUIET_SECONDS:
                return 'Trunk Recorder has stopped responding'
        return ''
    finally:
        if process.poll() is None:
            stop_container()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        log.join(5)
        process.stdout.close()


def run(folder: str, log_folder: str, stop: threading.Event):
    problem = None

    def report(text: str):
        nonlocal problem
        if text != problem:     # once, not at every retry
            say(text)
        problem = text

    stop_container()    # left over if this program was killed
    while not stop.is_set():
        config = read_config(folder)
        if config is None:
            stop.wait(POLL_SECONDS)     # the node has not written it yet
            continue
        for old in glob.glob(os.path.join(log_folder, '*.log')):
            if os.path.basename(old) != run_id(config) + '.log':
                os.remove(old)
        try:
            source = json.loads(config)['sources'][0]
            index = int(re.match(r'rtl=(\d+)', source['device'])[1])
            dongle = find_dongle(index)
            if dongle is None:
                report(f'Dongle number {index} is not connected')
                stop.wait(RETRY_SECONDS)
                continue
            say(f'Starting Trunk Recorder: dongle {index}, centre {source["center"] / 1e6:.4f} MHz')
            reason = run_once(folder, log_folder, config, dongle, stop)
        except (OSError, ValueError, KeyError, TypeError) as e:
            reason = f'Could not start Trunk Recorder: {e}'
        if reason:
            report(reason)
            stop.wait(RETRY_SECONDS)


def main():
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    run(FOLDER, LOG_FOLDER, stop)


if __name__ == '__main__':
    main()
