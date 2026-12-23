import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest

import helpers  # noqa: F401  (makes the node importable)
import p25
import run_p25

# Stands in for the docker command: `run` prints like Trunk Recorder until `stop`.
FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys, time
box = os.environ['FAKE_DOCKER']
args = sys.argv[1:]
with open(os.path.join(box, 'commands'), 'a') as f:
    f.write(json.dumps(args) + '\n')
stopped = os.path.join(box, 'stopped')
if args[0] == 'stop':
    open(stopped, 'w').close()
elif args[0] == 'run':
    if os.path.exists(stopped):
        os.remove(stopped)
    mode = open(os.path.join(box, 'mode')).read()
    if mode == 'crash':
        print('terminate called: no dongle', flush=True)
        sys.exit(134)
    n = 0
    while not os.path.exists(stopped):
        if mode != 'silent':
            n += 1
            print('reading', n, 'x' * 50, flush=True)
        time.sleep(0.01)
'''


class RunnerTest(unittest.TestCase):
    TIMES = {'POLL_SECONDS': 0.02, 'RETRY_SECONDS': 0.05, 'QUIET_SECONDS': 1}

    def setUp(self):
        self.box = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.box, True)
        self.folder, self.logs = (os.path.join(self.box, n) for n in ('p25', 'logs'))
        os.mkdir(self.folder)
        os.mkdir(self.logs)
        docker = os.path.join(self.box, 'docker')
        with open(docker, 'w') as f:
            f.write(FAKE_DOCKER)
        os.chmod(docker, os.stat(docker).st_mode | stat.S_IXUSR)
        self.mode('normal')
        self.dongle = os.path.join(self.box, 'dongle')
        open(self.dongle, 'w').close()

        env = {'PATH': self.box + os.pathsep + os.environ['PATH'], 'FAKE_DOCKER': self.box}
        old_env = dict(os.environ)
        os.environ.update(env)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old_env)))
        self.asked = []
        changes = {**self.TIMES, 'find_dongle': lambda index: self.asked.append(index) or (
            self.dongle if os.path.exists(self.dongle) else None),
            'node_user': lambda: (997, 983)}
        old = {k: getattr(run_p25, k) for k in [*changes, 'MAX_LOG_BYTES']}
        self.addCleanup(lambda: [setattr(run_p25, k, v) for k, v in old.items()])
        for k, v in changes.items():
            setattr(run_p25, k, v)
        self.stop = threading.Event()
        self.worker = threading.Thread(target=run_p25.run, args=(self.folder, self.logs, self.stop))
        self.addCleanup(self.finish)

    def finish(self):
        self.stop.set()
        if self.worker.is_alive():
            self.worker.join(10)
            self.assertFalse(self.worker.is_alive())

    def mode(self, name):
        with open(os.path.join(self.box, 'mode'), 'w') as f:
            f.write(name)

    def config(self, device=1, centre=773000000):
        data = json.dumps({'sources': [{'device': f'rtl={device},buflen=65536', 'center': centre}]}).encode()
        p25._write(os.path.join(self.folder, 'config.json'), data)
        return p25.run_id(data)

    def commands(self, kind):
        try:
            with open(os.path.join(self.box, 'commands')) as f:
                return [c for c in map(json.loads, f.read().splitlines()) if c[0] == kind]
        except FileNotFoundError:
            return []

    def until(self, condition, seconds=8):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, 'gave up waiting')
            time.sleep(0.01)

    def log(self, run):
        try:
            with open(os.path.join(self.logs, run + '.log')) as f:
                return f.read()
        except FileNotFoundError:
            return ''

    def test_container_gets_only_what_it_needs(self):
        self.worker.start()
        time.sleep(0.1)
        self.assertEqual(self.commands('run'), [], 'there are no settings yet')
        run = self.config(device=1)
        self.until(lambda: 'reading 3' in self.log(run))
        command = self.commands('run')[0]
        value = lambda option: command[command.index(option) + 1]
        self.assertEqual(self.asked[0], 1)
        self.assertEqual([command[i + 1] for i, a in enumerate(command) if a == '--device'], [self.dongle])
        self.assertEqual((value('--network'), value('--user'), value('--cap-drop')), ('none', '997:983', 'ALL'))
        self.assertEqual(value('-v'), self.folder + ':/app')
        self.assertNotIn('--privileged', command)
        self.assertRegex(' '.join(command), r'trunk-recorder:[\d.]+@sha256:[0-9a-f]{64} ')
        self.assertTrue(os.stat(os.path.join(self.logs, run + '.log')).st_mode & stat.S_IROTH)

    def test_new_settings_restart_it_with_their_own_log(self):
        first = self.config(centre=1)
        self.worker.start()
        self.until(lambda: self.log(first))
        second = self.config(centre=2)
        self.until(lambda: self.log(second))
        self.assertEqual(os.listdir(self.logs), [second + '.log'], 'old logs would fill the memory')
        self.assertEqual(len(self.commands('run')), 2)

    def test_crash_is_retried_and_explained(self):
        self.mode('crash')
        run = self.config()
        with self.assertLogsPrinted() as printed:
            self.worker.start()
            self.until(lambda: len(self.commands('run')) >= 3)
            self.finish()
        self.assertIn('no dongle', printed())
        self.assertIn('no dongle', self.log(run))

    def test_replugged_dongle_is_found_again(self):
        self.config()
        self.worker.start()
        self.until(lambda: self.commands('run'))
        os.remove(self.dongle)
        self.until(lambda: self.commands('stop'))
        self.dongle = os.path.join(self.box, 'dongle-2')
        time.sleep(0.2)
        self.assertEqual(len(self.commands('run')), 1, 'cannot run without a dongle')
        open(self.dongle, 'w').close()
        self.until(lambda: len(self.commands('run')) == 2)
        self.assertIn(self.dongle, self.commands('run')[1])

    def test_stuck_recorder_is_restarted(self):
        self.mode('silent')
        self.config()
        self.worker.start()
        self.until(lambda: len(self.commands('run')) >= 2)

    def test_log_cannot_fill_the_memory(self):
        run_p25.MAX_LOG_BYTES = 2000
        run = self.config()
        reader = p25.RecorderLog(run)
        reader.path = os.path.join(self.logs, run + '.log')
        self.worker.start()
        self.until(lambda: self.log(run))
        reader.read()
        self.until(lambda: reader.read()[1], 5)     # the node notices the new file
        self.assertLess(os.path.getsize(reader.path), 4000)

    def test_stopping_stops_the_container(self):
        self.config()
        self.worker.start()
        self.until(lambda: self.commands('run'))
        self.finish()
        self.assertTrue(self.commands('stop'))
        self.assertIn(run_p25.NAME, self.commands('stop')[-1])

    def assertLogsPrinted(self):
        import contextlib
        import io

        @contextlib.contextmanager
        def capture():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                yield out.getvalue
        return capture()


class DongleTest(unittest.TestCase):
    def test_no_dongle(self):
        try:
            self.assertIsNone(run_p25.find_dongle(40))
        except OSError:
            self.skipTest('libusb is not installed')



class ServiceFileTest(unittest.TestCase):
    def test_stopping_never_leaves_the_container_behind(self):
        # It would keep the dongle busy. systemd's default is to signal every process of the
        # service, which on a real Pi sometimes killed "docker stop" before it did anything.
        with open(os.path.join(os.path.dirname(__file__), '..', 'scannerintel-p25.service')) as f:
            lines = f.read().splitlines()
        self.assertIn('KillMode=mixed', lines)
        self.assertIn(f'ExecStopPost=-/usr/bin/docker rm -f {run_p25.NAME}', lines)


if __name__ == '__main__':
    unittest.main()
