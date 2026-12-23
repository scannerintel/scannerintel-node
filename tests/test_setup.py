import os
import shutil
import stat
import tempfile
import unittest
from unittest import mock

import requests

from helpers import FakeServer
import config
import setup_radio

SETTINGS = '''# My notes
server:
  url: {url}

email: "someone@example.com"

node:
  device_index: 1           # the V4
  bias_tee: false
  location:
    lat: {lat}
    lon: -84.5
    description: null
'''


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.path = os.path.join(self.folder, 'config.yml')
        self.server = FakeServer().__enter__()
        self.addCleanup(self.server.__exit__)
        self.server.system_list = [
            {'id': 'sys_a', 'name': 'River Counties', 'county': 'Kenton', 'state': 'KY', 'distance_km': 8},
            {'id': 'sys_b', 'name': 'State System', 'county': '', 'state': 'KY', 'distance_km': None}]
        self.write()
        self.commands = []
        self.failing = None

        def command(*args):
            self.commands.append(' '.join(args))
            if self.failing and self.failing in self.commands[-1]:
                raise setup_radio.SetupError('that failed')
        for name, value in {'run_command': command, 'pi_model': lambda: 'Raspberry Pi 4 Model B Rev 1.5',
                            'has_docker': lambda: True, 'is_64_bit': lambda: True, 'free_bytes': lambda: 20e9,
                            'service_installed': lambda: True, 'requests': self}.items():
            patch = mock.patch.object(setup_radio, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, extra='', lat=39.0):
        with open(self.path, 'w') as f:
            f.write(SETTINGS.format(url='https://api.example.com', lat=lat) + extra)
        os.chmod(self.path, 0o640)

    # Stands in for the requests module: real settings only allow HTTPS, the test server has none
    exceptions = requests.exceptions

    def get(self, url, **options):
        return requests.get(url.replace('https://api.example.com', self.server.url), **options)

    def read(self):
        with open(self.path) as f:
            return f.read()

    def setup(self, *answers, restart=True):
        answers = list(answers)
        self.printed = []

        def ask(question):
            self.printed.append(question)
            if not answers:
                raise EOFError
            return answers.pop(0)
        with mock.patch('builtins.print', lambda *a, **k: self.printed.append(' '.join(map(str, a)))):
            code = setup_radio.setup(self.path, restart=restart, ask=ask)
        self.assertEqual(answers, [], 'not all answers were asked for')
        return code

    def radio(self):
        return config.load_config(self.path).radio

    def test_choose_a_nearby_system(self):
        self.assertEqual(self.setup('2', '1'), 0)
        self.assertIn('lat=39.0', self.server.gets[0])
        self.assertEqual((self.radio().mode, self.radio().system_id), ('p25', 'sys_a'))
        settings = config.load_config(self.path)
        self.assertEqual((settings.email, settings.node.device_index), ('someone@example.com', 1))
        self.assertIn('# the V4', self.read())
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o640)
        joined = '\n'.join(self.commands)
        for text in ('docker pull', 'systemctl enable scannerintel-p25', 'systemctl restart scannerintel-node'):
            self.assertIn(text, joined)
        self.assertLess(joined.index('docker pull'), joined.index('systemctl enable'))

    def test_type_in_a_system_that_is_not_listed(self):
        self.assertEqual(self.setup('2', '3', 'Lake "County" P25', 'Lake', 'ohio', 'OH',
                                    '1090, 773.1', '773.40625 774.15625, 773.40625'), 0)
        system = self.radio().system
        self.assertEqual(system, {'name': 'Lake "County" P25', 'county': 'Lake', 'state': 'OH',
                                  'control_channels': [773406250, 774156250]})

    def test_without_a_location_it_asks_for_the_state(self):
        self.write(lat='null')
        self.assertEqual(self.setup('2', 'KY', '2'), 0)
        self.assertIn('state=KY', self.server.gets[0])
        self.assertEqual(self.radio().system_id, 'sys_b')

    def test_back_to_analog(self):
        self.write('\nradio:\n  mode: p25\n  system_id: sys_a\n\nother: 1\n')
        self.assertEqual(self.setup('1'), 0)
        self.assertEqual(self.radio().mode, 'analog')
        self.assertNotIn('sys_a', self.read())
        self.assertIn('other: 1', self.read())
        self.assertIn('systemctl disable --now scannerintel-p25', self.commands)

    def test_changing_the_system_leaves_one_radio_section(self):
        self.write('\nradio:\n  mode: p25\n  # chosen earlier\n\n  system_id: sys_old\n')
        self.assertEqual(self.setup('', '2'), 0, 'Enter should keep the current mode')
        self.assertEqual(self.read().count('radio:'), 1)
        self.assertEqual(self.radio().system_id, 'sys_b')

    def test_failed_download_changes_nothing(self):
        before = self.read()
        self.failing = 'docker pull'
        self.assertEqual(self.setup('2', '1'), 1)
        self.assertEqual(self.read(), before)
        self.assertFalse([c for c in self.commands if 'systemctl' in c and 'docker' not in c])

    def test_giving_up_changes_nothing(self):
        before = self.read()
        self.assertEqual(self.setup('2'), 1)
        self.assertEqual((self.read(), self.commands), (before, []))

    def test_machines_that_cannot_do_it(self):
        for name, value, text in (('pi_model', lambda: 'Raspberry Pi 3 Model B Plus Rev 1.3', 'Pi 4'),
                                  ('pi_model', lambda: 'Raspberry Pi Zero 2 W Rev 1.0', 'Pi 4'),
                                  ('is_64_bit', lambda: False, '64-bit'),
                                  ('free_bytes', lambda: 1e9, 'GB'),
                                  ('service_installed', lambda: False, 'update.sh')):
            with mock.patch.object(setup_radio, name, value):
                self.assertEqual(self.setup('2'), 1)
                self.assertIn(text, ' '.join(self.printed))
                self.assertEqual(self.commands, [])
        for model in ('Raspberry Pi 5 Model B Rev 1.0', 'Raspberry Pi 400 Rev 1.0',
                      'Raspberry Pi Compute Module 4 Rev 1.0', ''):
            with mock.patch.object(setup_radio, 'pi_model', lambda: model):
                self.assertEqual(self.setup('2', '1'), 0, model)

    def test_docker_is_installed_when_missing(self):
        with mock.patch.object(setup_radio, 'has_docker', lambda: False):
            self.assertEqual(self.setup('2', '1'), 0)
        self.assertTrue(any('docker.io' in c for c in self.commands))

    def test_installer_starts_the_node_itself(self):
        self.assertEqual(self.setup('2', '1', restart=False), 0)
        self.assertFalse([c for c in self.commands if 'restart' in c])

    def test_server_away(self):
        self.server.__exit__()
        with mock.patch.object(setup_radio, 'TIMEOUT', 1):
            self.assertEqual(self.setup('2'), 1)
        self.assertEqual(self.commands, [])


if __name__ == '__main__':
    unittest.main()
