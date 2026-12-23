import collections
import os
import select
import shutil
import subprocess
import tempfile
import threading
import time

from config import SAMPLE_RATE
from logger import get_logger
from uploader import Uploader

log = get_logger('streamer')

SEGMENT_SECONDS = 10
HEARTBEAT_SECONDS = 60
SUMMARY_SECONDS = 600

# With the squelch closed rtl_fm says nothing at all, so a radio that has quietly
# died looks like a quiet channel. Restarting now and then covers that case.
QUIET_RESTART_SECONDS = 3600

# Printed by librtlsdr when the dongle disappears. Older rtl_fm versions print it
# and then hang instead of exiting.
RADIO_LOST = ('cb transfer status', 'Device error detected')


def rtl_fm_command(device_index: int, frequency_hz: int, modulation: str,
                   gain: float, squelch: int, bias_tee: bool = False) -> list:
    cmd = ['rtl_fm', '-d', str(device_index), '-f', str(frequency_hz),
           '-M', modulation, '-s', str(SAMPLE_RATE)]
    if modulation == 'am':
        cmd += ['-E', 'dc']     # the carrier shows up as a constant offset in AM
    cmd += ['-g', str(gain)]
    if squelch:
        cmd += ['-l', str(squelch)]
    if bias_tee:
        cmd.append('-T')
    return cmd + ['-']


def finished_segments(folder: str) -> list:
    """(file name, length in ms) for each segment ffmpeg has finished writing."""
    try:
        with open(os.path.join(folder, 'playlist.m3u8')) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return []
    segments, length_ms = [], 0
    for line in lines:
        if line.startswith('#EXTINF:'):
            length_ms = round(float(line[8:].split(',')[0]) * 1000)
        elif line and not line.startswith('#'):
            segments.append((line, length_ms))
    return segments


class SilenceFiller(threading.Thread):
    """Copies audio from rtl_fm to ffmpeg, adding silence while the squelch is closed.

    rtl_fm stops writing when nobody is talking. Without the silence the stream
    would stall and the server would mark this node offline.
    """

    LAG_SECONDS = 0.5   # how late audio may be before it counts as silence

    def __init__(self, source, sink):
        super().__init__(daemon=True)
        self.source = source
        self.sink = sink
        self.last_audio = time.monotonic()
        self.audio_bytes = 0

    def run(self):
        started = time.monotonic()
        written = 0
        odd = b''
        fd = self.source.fileno()
        try:
            while True:
                if select.select([fd], [], [], 0.1)[0]:
                    data = os.read(fd, 65536)
                    if not data:
                        return
                    data = odd + data
                    cut = len(data) & ~1    # samples are two bytes, keep them whole
                    data, odd = data[:cut], data[cut:]
                    self.sink.write(data)
                    written += cut
                    self.audio_bytes += cut
                    self.last_audio = time.monotonic()
                due = int((time.monotonic() - started - self.LAG_SECONDS) * SAMPLE_RATE) * 2
                if due > written:
                    self.sink.write(bytes(due - written))
                    written = due
                self.sink.flush()
        except (BrokenPipeError, ValueError, OSError):
            return      # ffmpeg went away or the pipeline is being stopped


class Streamer:
    def __init__(self, stream_key: str, frequency_hz: int, modulation: str,
                 device_index: int, gain: float, squelch: int,
                 uploader: Uploader, bias_tee: bool = False):
        self.stream_key = stream_key
        self.uploader = uploader
        self.rtl_command = rtl_fm_command(device_index, frequency_hz, modulation,
                                          gain, squelch, bias_tee)
        self._rtl = None
        self._ffmpeg = None
        self._filler = None
        self._radio_lost = threading.Event()
        self._messages = collections.deque(maxlen=5)

    def run(self, stop: threading.Event) -> str:
        """Stream until something ends it.

        Returns 'stopped' (asked to stop), 'radio_failed' (radio or ffmpeg died) or
        'reregister' (the server no longer accepts this node's key or stream).
        """
        folder = tempfile.mkdtemp(prefix='sis_')
        try:
            self._start(folder)
            return self._watch(folder, stop)
        except OSError as e:
            log.error("Could not start streaming", error=str(e))
            return 'radio_failed'
        finally:
            self._stop()
            shutil.rmtree(folder, ignore_errors=True)

    def _start(self, folder: str):
        log.info("Starting radio", command=' '.join(self.rtl_command))
        self._rtl = subprocess.Popen(self.rtl_command, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)
        self._ffmpeg = subprocess.Popen([
            'ffmpeg', '-hide_banner', '-loglevel', 'warning',
            '-f', 's16le', '-ar', str(SAMPLE_RATE), '-ac', '1', '-i', 'pipe:0',
            '-codec:a', 'aac', '-b:a', '32k',
            '-f', 'hls', '-hls_time', str(SEGMENT_SECONDS), '-hls_list_size', '10',
            '-hls_flags', 'delete_segments+temp_file',
            '-hls_segment_filename', os.path.join(folder, 'seg%d.ts'),
            os.path.join(folder, 'playlist.m3u8'),
        ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for name, proc in (('rtl_fm', self._rtl), ('ffmpeg', self._ffmpeg)):
            threading.Thread(target=self._read_messages, args=(name, proc.stderr),
                             daemon=True).start()
        self._filler = SilenceFiller(self._rtl.stdout, self._ffmpeg.stdin)
        self._filler.start()

    def _read_messages(self, name: str, stream):
        """Keep the last few messages for error reports, and spot a lost radio."""
        try:
            for raw in stream:
                line = raw.decode(errors='replace').strip()
                if line:
                    self._messages.append(f'{name}: {line}')
                if any(text in line for text in RADIO_LOST):
                    self._radio_lost.set()
        except ValueError:
            pass    # closed while stopping

    def _watch(self, folder: str, stop: threading.Event) -> str:
        sent = set()
        sent_count = 0
        next_heartbeat = 0.0
        next_summary = time.monotonic() + SUMMARY_SECONDS

        while not stop.wait(1):
            now = time.monotonic()
            problem = self._problem(now)
            if problem:
                log.error("Radio stream stopped", reason=problem,
                          details=' / '.join(self._messages))
                return 'radio_failed'

            segments = finished_segments(folder)
            sent &= {name for name, _ in segments}
            for name, length_ms in segments:
                if name in sent:
                    continue
                status = self._send(os.path.join(folder, name), length_ms)
                if status in (401, 404):
                    log.warning("Server no longer recognises this node", status=status)
                    return 'reregister'
                if status == 'retry':
                    break       # keep the order: try this one again next time round
                sent.add(name)
                sent_count += 1
                if sent_count == 1:
                    log.info("Streaming", stream_key=self.stream_key)

            if now >= next_heartbeat:
                self.uploader.heartbeat()
                next_heartbeat = now + HEARTBEAT_SECONDS
            if now >= next_summary:
                log.info("Still streaming", segments_sent=sent_count,
                         seconds_of_audio=self._filler.audio_bytes // (SAMPLE_RATE * 2))
                next_summary = now + SUMMARY_SECONDS

        return 'stopped'

    def _problem(self, now: float):
        if self._radio_lost.is_set():
            return 'radio disconnected'
        if self._rtl.poll() is not None:
            return f'rtl_fm exited with code {self._rtl.returncode}'
        if self._ffmpeg.poll() is not None:
            return f'ffmpeg exited with code {self._ffmpeg.returncode}'
        if now - self._filler.last_audio > QUIET_RESTART_SECONDS:
            return 'nothing heard for an hour, restarting in case the radio is stuck'
        return None

    def _send(self, path: str, length_ms: int):
        """Upload one segment. Returns a status code, or 'retry' to try again later."""
        try:
            with open(path, 'rb') as f:
                data = f.read()
        except FileNotFoundError:
            return 200      # too old, ffmpeg has already removed it
        result = self.uploader.upload_segment(self.stream_key, data, length_ms)
        if result['ok']:
            return 200
        log.warning("Segment upload failed", error=result['error'])
        status = result.get('status')
        if status is None or status == 429 or status >= 500:
            return 'retry'
        return status

    def _stop(self):
        for name, proc in (('rtl_fm', self._rtl), ('ffmpeg', self._ffmpeg)):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        if self._filler and self._filler.is_alive():
            self._filler.join(timeout=5)
        for proc in (self._rtl, self._ffmpeg):
            for pipe in (proc.stdin, proc.stdout, proc.stderr) if proc else ():
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass
