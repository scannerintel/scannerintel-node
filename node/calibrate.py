import array
import math
import statistics
import subprocess
import tempfile
import threading
from typing import NamedTuple, Optional

from config import SAMPLE_RATE, load_state, update_state
from logger import get_logger

log = get_logger('calibrate')

GAIN_STEPS = (0, 10, 20, 30, 40, 49)

# Noise is measured on the channel and on either side of it, and the quietest
# spot wins. Otherwise a station that never stops talking (airport ATIS, weather
# radio) would be mistaken for noise and squelched out for good.
OFFSETS_HZ = (0, -75000, -37500, 37500, 75000)

# Open the squelch when the signal is twice the noise level (6 dB).
SQUELCH_MARGIN = 2.0

# Stop raising the gain once the noise coming in is clearly above the receiver's
# own noise (10 dB). More gain than that only makes it easier to overload.
ENOUGH_NOISE = 3.2

BLOCK = 260        # samples rtl_fm looks at each time it decides on squelch
SETTLE_SECONDS = 0.3
MEASURE_SECONDS = 0.5
START_TIMEOUT = 10


class CalibrationError(Exception):
    pass


class Levels(NamedTuple):
    gain: float
    squelch: int


def squelch_rms(samples) -> float:
    """Signal level on the scale rtl_fm's -l option uses.

    rtl_fm adds a constant offset to its samples and ignores it when it applies
    the squelch, so it has to be left out here too.
    """
    count = len(samples)
    mean = sum(samples) / count
    return math.sqrt(max(0.0, sum(s * s for s in samples) / count - mean * mean))


class Calibrator:
    def __init__(self, device_index: int, frequency_hz: int, modulation: str,
                 bias_tee: bool = False, fixed_gain: Optional[float] = None,
                 fixed_squelch: Optional[int] = None,
                 stop: Optional[threading.Event] = None):
        self.device_index = device_index
        self.frequency_hz = frequency_hz
        self.modulation = modulation
        self.bias_tee = bias_tee
        self.fixed_gain = fixed_gain
        self.fixed_squelch = fixed_squelch
        self.stop = stop or threading.Event()

    def levels(self, force: bool = False) -> Levels:
        """Gain and squelch to use: fixed values, then saved ones, then measured."""
        if self.fixed_gain is not None and self.fixed_squelch is not None:
            return Levels(self.fixed_gain, self.fixed_squelch)

        setup = {'frequency_hz': self.frequency_hz, 'device_index': self.device_index,
                 'bias_tee': self.bias_tee, 'fixed_gain': self.fixed_gain}
        saved = load_state().get('calibration')
        if not force and isinstance(saved, dict) and saved.get('setup') == setup:
            measured = Levels(saved['gain'], saved['squelch'])
        else:
            measured = self._measure()
            try:
                update_state(calibration={'setup': setup, **measured._asdict()})
            except OSError as e:
                log.warning("Could not save calibration", error=str(e))

        if self.fixed_squelch is not None:
            return Levels(measured.gain, self.fixed_squelch)
        return measured

    def _measure(self) -> Levels:
        log.info("Starting calibration", frequency_hz=self.frequency_hz,
                 device_index=self.device_index)

        probe_gain = self.fixed_gain if self.fixed_gain is not None else 30
        spots = {self.frequency_hz + off: self.measure_noise(self.frequency_hz + off, probe_gain)
                 for off in OFFSETS_HZ}
        quiet = min(spots, key=spots.get)

        if self.fixed_gain is not None:
            gain, noise = self.fixed_gain, spots[quiet]
        else:
            receiver_noise = None
            for gain in GAIN_STEPS:
                noise = self.measure_noise(quiet, gain)
                if receiver_noise is None:
                    receiver_noise = max(noise, 1.0)
                elif noise >= receiver_noise * ENOUGH_NOISE:
                    break

        levels = Levels(gain, max(1, math.ceil(noise * SQUELCH_MARGIN)))
        log.info("Calibration complete", gain=levels.gain, squelch=levels.squelch,
                 noise=round(noise, 1))
        return levels

    def measure_noise(self, frequency_hz: int, gain: float) -> float:
        """Typical noise level on a frequency, from half a second of raw samples."""
        if self.stop.is_set():
            raise CalibrationError("stopped")

        cmd = ['rtl_fm', '-d', str(self.device_index), '-f', str(frequency_hz),
               '-M', 'raw', '-s', str(SAMPLE_RATE), '-g', str(gain)]
        if self.bias_tee:
            cmd.append('-T')
        cmd.append('-')

        skip = int(SETTLE_SECONDS * SAMPLE_RATE) * 4       # 4 bytes per I/Q sample
        need = skip + int(MEASURE_SECONDS * SAMPLE_RATE) * 4
        data = b''
        with tempfile.TemporaryFile() as errors:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors)
            watchdog = threading.Timer(START_TIMEOUT, proc.kill)
            watchdog.start()
            try:
                while len(data) < need:
                    chunk = proc.stdout.read(4096)
                    if not chunk:
                        break
                    data += chunk
            finally:
                watchdog.cancel()
                proc.stdout.close()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if len(data) < need:
                errors.seek(0)
                lines = errors.read().decode(errors='replace').strip().splitlines()
                raise CalibrationError("radio gave no samples: " + ' / '.join(lines[-3:]))

        samples = array.array('h', data[skip:need])
        blocks = [squelch_rms(samples[i:i + BLOCK])
                  for i in range(0, len(samples) - BLOCK + 1, BLOCK)]
        return statistics.median(blocks)
