import threading
import unittest

from helpers import FakeRadio
import config
from calibrate import Calibrator, CalibrationError, squelch_rms


def calibrator(freq=118975000, **kw):
    return Calibrator(device_index=0, frequency_hz=freq, modulation='am', **kw)


class CalibrateTest(unittest.TestCase):
    def test_noise_level_ignores_the_constant_offset_rtl_fm_adds(self):
        self.assertEqual(squelch_rms([31, 31] * 130), 0)
        self.assertEqual(squelch_rms([31 + 10, 31 - 10] * 130), 10)

    def test_squelch_opens_above_noise_but_not_far_above(self):
        with FakeRadio(FAKE_NOISE=5):
            levels = calibrator().levels()
            noise = calibrator().measure_noise(118975000, levels.gain)
            self.assertGreater(levels.squelch, noise * 1.5)
            self.assertLess(levels.squelch, noise * 3)

    def test_always_on_station_does_not_raise_the_squelch_above_itself(self):
        with FakeRadio(FAKE_NOISE=5):
            quiet = calibrator().levels(force=True)
        with FakeRadio(FAKE_NOISE=5, FAKE_CARRIER_HZ=118975000):
            busy = calibrator().levels(force=True)
        self.assertLess(busy.squelch, quiet.squelch * 1.5)

    def test_saved_calibration_is_reused_for_the_same_frequency(self):
        with FakeRadio() as radio:
            first = calibrator().levels()
            runs = len(radio.commands())
            self.assertEqual(calibrator().levels(), first)
            self.assertEqual(len(radio.commands()), runs)

    def test_new_frequency_is_calibrated_again(self):
        with FakeRadio() as radio:
            calibrator().levels()
            runs = len(radio.commands())
            calibrator(freq=119700000).levels()
            self.assertGreater(len(radio.commands()), runs)

    def test_radio_that_cannot_open_is_reported_and_nothing_is_saved(self):
        with FakeRadio('busy'):
            with self.assertRaises(CalibrationError) as caught:
                calibrator().levels()
            self.assertIn('Failed to open', str(caught.exception))
            self.assertEqual(config.load_state(), {})

    def test_fixed_values_from_config_skip_calibration(self):
        with FakeRadio() as radio:
            levels = calibrator(fixed_gain=20.7, fixed_squelch=0).levels()
            self.assertEqual((levels.gain, levels.squelch), (20.7, 0))
            self.assertEqual(radio.commands(), [])

    def test_stops_promptly_when_asked(self):
        stop = threading.Event()
        stop.set()
        with FakeRadio() as radio:
            with self.assertRaises(CalibrationError):
                calibrator(stop=stop).levels()
            self.assertEqual(radio.commands(), [])


if __name__ == '__main__':
    unittest.main()
