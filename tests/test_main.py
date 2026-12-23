import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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
            listed = re.search(r'for f in ([a-z0-9._ ]+\.py); do', self.read(script)).group(1).split()
            self.assertEqual(sorted(listed), files, script)

    def test_readme_only_shows_commands_that_exist(self):
        shown = set(re.findall(r'(?:main\.py|scannerintel-node) (--[a-z]+)', self.read('README.md')))
        self.assertTrue(shown)
        self.assertLessEqual(shown, {'--config', '--test', '--calibrate', '--setup'})

    def test_scripts_install_every_service(self):
        for script in ('install.sh', 'update.sh'):
            for service in (f for f in os.listdir(ROOT) if f.endswith('.service')):
                self.assertIn(service, self.read(script), script)

    def test_node_updated_by_the_previous_updater_still_works(self):
        # update.sh of version 1.1.0 only knows these files
        with tempfile.TemporaryDirectory() as folder:
            for f in ('main', 'uploader', 'streamer', 'calibrate', 'config', 'logger'):
                shutil.copy(os.path.join(ROOT, 'node', f + '.py'), folder)
            settings = os.path.join(folder, 'config.yml')
            with open(settings, 'w') as f:
                f.write('server:\n  url: https://127.0.0.1:9\n')
            code = ('import sys; sys.path.insert(0, "."); import main; '
                    'main.run_node = lambda *a: print("ANALOG STARTED"); main.main()')
            start = lambda *args: subprocess.run(
                [sys.executable, '-c', code, '--config', settings, *args],
                cwd=folder, capture_output=True, text=True, timeout=30)
            self.assertIn('ANALOG STARTED', start().stdout)
            self.assertIn('update.sh', start('--setup').stdout)


class P25MainTest(unittest.TestCase):
    def start(self, *args, status=None):
        with tempfile.TemporaryDirectory() as folder:
            settings = os.path.join(folder, 'config.yml')
            with open(settings, 'w') as f:
                f.write('server:\n  url: https://127.0.0.1:9\nradio:\n  mode: p25\n  system_id: sys_1\n')
            if status:
                with open(os.path.join(folder, 'p25_status.json'), 'w') as f:
                    json.dump(status, f)
            return subprocess.run([sys.executable, os.path.join(ROOT, 'node', 'main.py'), '--config', settings, *args],
                                  env={**os.environ, 'STATE_DIRECTORY': folder},
                                  capture_output=True, text=True, timeout=30)

    def test_test_shows_what_the_running_node_receives(self):
        good = {'system': 'My System', 'tower': 'Kenton', 'decode_rate': 38, 'calls_sent': 12,
                'low_voltage': True, 'problem': '', 'updated': int(time.time())}
        run = self.start('--test', status=good)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        for text in ('My System', 'Kenton', '38', '12', 'power supply'):
            self.assertIn(text, run.stdout)
        run = self.start('--test', status={**good, 'problem': 'No tower can be received'})
        self.assertEqual(run.returncode, 1)
        self.assertIn('No tower can be received', run.stdout)

    def test_test_says_when_the_node_is_not_running(self):
        for status in (None, {'updated': int(time.time()) - 7200, 'system': 'x'}):
            run = self.start('--test', status=status)
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertIn('systemctl start scannerintel-node', run.stdout)


if __name__ == '__main__':
    unittest.main()
