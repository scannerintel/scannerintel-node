import os
import re
import threading
import time
import unittest

from helpers import ROOT, FakeRadio, FakeServer
import config
import main
from uploader import Uploader


def settings(**node):
    return config.Config(server=config.ServerConfig(),
                         node=config.NodeConfig(fixed_gain=30, fixed_squelch=12, **node))


def run_node(server, until, seconds=25):
    stop = threading.Event()
    worker = threading.Thread(
        target=main.run_node, args=(settings(), Uploader(server.url), 'x', stop))
    started = time.monotonic()
    worker.start()
    while worker.is_alive() and not until() and time.monotonic() - started < seconds:
        time.sleep(0.1)
    alive = worker.is_alive()
    stop.set()
    worker.join(15)
    return alive


class RunNodeTest(unittest.TestCase):
    def setUp(self):
        self._delay = main.RETRY_SECONDS
        main.RETRY_SECONDS = 0.2

    def tearDown(self):
        main.RETRY_SECONDS = self._delay

    def test_radio_glitch_restarts_the_stream_instead_of_quitting(self):
        with FakeRadio('exit') as radio, FakeServer() as server:
            alive = run_node(server, until=lambda: len(radio.commands()) >= 3)
            self.assertTrue(alive)
            self.assertGreaterEqual(len(radio.commands()), 3)

    def test_long_server_outage_does_not_stop_the_node(self):
        with FakeRadio('tone') as radio, FakeServer() as server:
            server.fail_register = 6
            alive = run_node(server, until=lambda: radio.commands())
            self.assertTrue(alive)
            self.assertEqual(server.registrations, 7)

    def test_no_assignment_waits_instead_of_quitting(self):
        with FakeRadio('tone') as radio, FakeServer() as server:
            server.facility = None
            started = time.monotonic()
            alive = run_node(server, until=lambda: time.monotonic() - started > 2)
            self.assertTrue(alive)
            self.assertEqual(server.registrations, 1)
            self.assertEqual(radio.commands(), [])


class PackagingTest(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(ROOT, name), encoding='utf-8') as f:
            return f.read()

    def test_banner_shows_the_real_version(self):
        # update.sh reads the version out of this banner
        self.assertEqual(re.search(r'Node v([0-9.]+)', self.read('node/main.py')).group(1),
                         config.VERSION)

    def test_service_has_a_folder_and_always_restarts(self):
        unit = self.read('scannerintel-node.service')
        self.assertIn('StateDirectory=scannerintel\n', unit)
        self.assertIn('Restart=always\n', unit)
        self.assertIn('StartLimitIntervalSec=0\n', unit)

    def test_scripts_download_every_node_file(self):
        files = sorted(f for f in os.listdir(os.path.join(ROOT, 'node')) if f.endswith('.py'))
        for script in ('install.sh', 'update.sh'):
            listed = re.search(r'for f in ([a-z._ ]+\.py); do', self.read(script)).group(1).split()
            self.assertEqual(sorted(listed), files, script)

    def test_readme_only_shows_commands_that_exist(self):
        shown = set(re.findall(r'(?:main\.py|scannerintel-node) (--[a-z]+)', self.read('README.md')))
        self.assertTrue(shown)
        self.assertLessEqual(shown, {'--config', '--test', '--calibrate'})


if __name__ == '__main__':
    unittest.main()
