import os
import threading
import time
import unittest

from helpers import FakeRadio, FakeServer
from streamer import Streamer, finished_segments, rtl_fm_command
from uploader import Uploader


def run_streamer(server, seconds, until=None):
    """Runs a streamer until it returns, `until()` is true, or time runs out."""
    uploader = Uploader(server.url)
    uploader.register(hardware_fingerprint='x')
    stop = threading.Event()
    streamer = Streamer(stream_key='abc-123', frequency_hz=118975000, modulation='am',
                        device_index=0, gain=30, squelch=12, uploader=uploader)
    result = []
    worker = threading.Thread(target=lambda: result.append(streamer.run(stop)))
    started = time.monotonic()
    worker.start()
    while worker.is_alive() and time.monotonic() - started < seconds:
        if until and until():
            break
        time.sleep(0.1)
    stop.set()
    worker.join(15)
    return result[0], time.monotonic() - started


class CommandTest(unittest.TestCase):
    def command(self, **kw):
        base = dict(device_index=1, frequency_hz=460050000, modulation='fm', gain=30, squelch=12)
        base.update(kw)
        return ' '.join(rtl_fm_command(**base))

    def test_tunes_one_narrow_channel_with_squelch(self):
        self.assertEqual(self.command(),
                         'rtl_fm -d 1 -f 460050000 -M fm -s 16000 -g 30 -l 12 -')

    def test_airband_removes_the_carrier_offset(self):
        self.assertIn('-M am -s 16000 -E dc', self.command(modulation='am'))

    def test_antenna_power_is_used_while_streaming(self):
        self.assertIn(' -T ', self.command(bias_tee=True))
        self.assertNotIn(' -T ', self.command())

    def test_squelch_zero_means_always_open(self):
        self.assertNotIn('-l', self.command(squelch=0))


class SegmentListTest(unittest.TestCase):
    def test_only_finished_segments_are_listed_with_real_lengths(self):
        with FakeRadio() as radio:
            with open(os.path.join(radio.dir, 'playlist.m3u8'), 'w') as f:
                f.write('#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:9.984000,\nseg3.ts\n'
                        '#EXTINF:4.500000,\nseg4.ts\n')
            open(os.path.join(radio.dir, 'seg5.ts'), 'w').close()
            self.assertEqual(finished_segments(radio.dir), [('seg3.ts', 9984), ('seg4.ts', 4500)])

    def test_no_playlist_yet(self):
        with FakeRadio() as radio:
            self.assertEqual(finished_segments(radio.dir), [])


class StreamTest(unittest.TestCase):
    def test_quiet_channel_still_sends_a_continuous_stream(self):
        with FakeRadio('squelched'), FakeServer() as server:
            reason, _ = run_streamer(server, 30, until=lambda: server.segments)
            self.assertEqual(reason, 'stopped')
            self.assertEqual(len(server.segments), 1)
            self.assertAlmostEqual(server.segments[0][0], 10000, delta=300)

    def test_failed_upload_is_sent_again(self):
        with FakeRadio('tone'), FakeServer() as server:
            server.fail_next = [503]
            run_streamer(server, 30, until=lambda: server.segments)
            self.assertEqual(server.fail_next, [])
            self.assertEqual(len(server.segments), 1)

    def test_rejected_key_asks_for_a_new_registration(self):
        with FakeRadio('tone'), FakeServer() as server:
            server.fail_next = [401]
            reason, _ = run_streamer(server, 30)
            self.assertEqual(reason, 'reregister')

    def test_unplugged_radio_is_noticed_even_if_rtl_fm_hangs(self):
        with FakeRadio('unplugged'), FakeServer() as server:
            reason, seconds = run_streamer(server, 20)
            self.assertEqual(reason, 'radio_failed')
            self.assertLess(seconds, 8)

    def test_radio_program_exit_is_noticed(self):
        with FakeRadio('exit'), FakeServer() as server:
            reason, seconds = run_streamer(server, 20)
            self.assertEqual(reason, 'radio_failed')
            self.assertLess(seconds, 8)


if __name__ == '__main__':
    unittest.main()
