import json
import os
import stat
import unittest

from helpers import FakeRadio, FakeServer
import config
from uploader import Uploader


class StateTest(unittest.TestCase):
    def test_registering_keeps_saved_calibration(self):
        with FakeRadio(), FakeServer() as server:
            config.update_state(calibration={'gain': 30, 'squelch': 12})
            Uploader(server.url).register(hardware_fingerprint='x')
            self.assertEqual(config.load_state()['calibration'], {'gain': 30, 'squelch': 12})
            self.assertEqual(config.load_state()['device_id'], 'node_1')

    def test_capital_letters_in_the_assigned_mode_are_understood(self):
        with FakeRadio(), FakeServer() as server:
            server.facility = dict(server.facility, modulation='AM')
            self.assertEqual(Uploader(server.url).register(hardware_fingerprint='x').facility.modulation, 'am')

    def test_state_lives_in_the_service_folder_and_is_private(self):
        with FakeRadio() as radio:
            config.update_state(device_id='n')
            path = os.path.join(radio.state, 'state.json')
            with open(path) as f:
                self.assertEqual(json.load(f), {'device_id': 'n'})
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_registration_still_works_when_state_cannot_be_saved(self):
        with FakeRadio(), FakeServer() as server:
            blocker = os.path.join(os.environ['STATE_DIRECTORY'], 'state.json.tmp')
            os.mkdir(blocker)
            state = Uploader(server.url).register(hardware_fingerprint='x')
            self.assertEqual(state.device_id, 'node_1')

    def test_damaged_state_file_is_treated_as_empty(self):
        with FakeRadio() as radio:
            with open(os.path.join(radio.state, 'state.json'), 'w') as f:
                f.write('{"calib')
            self.assertEqual(config.load_state(), {})


if __name__ == '__main__':
    unittest.main()
