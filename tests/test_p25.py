import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from collections import Counter

from helpers import FakeServer
import config
import p25
from uploader import Uploader

KENTON = [774156250, 774631250, 773406250, 771268750]
CAMPBELL = [772556250, 772818750, 774431250, 774681250]


def system(**changes):
    return {'id': 'sys_1', 'name': 'Test System', 'wacn': 'BEE00', 'sysid': '978', 'version': 'v1',
            'verified': True,
            'sites': [{'id': 'kenton', 'name': 'Kenton', 'control_channels': KENTON},
                      {'id': 'campbell', 'name': 'Campbell', 'control_channels': CAMPBELL}],
            'talkgroups': [{'tgid': 30000, 'name': 'Dispatch, "Fire"\n1', 'state': 'enabled'},
                           {'tgid': 7, 'name': '', 'state': 'ignored'}], **changes}


def write_call(folder, tgid=30000, age=5, length_ms=8440, encrypted=0, num=1, finish=True, **changes):
    """Files as Trunk Recorder 5.2.2 leaves them.

    It writes the details, then the audio, and when both are done it runs our command,
    which moves them to the "done" folder. Encrypted calls only get details.
    """
    start = int((time.time() - age) * 1000)
    day = os.path.join(folder, 'rec', 'p25', '2026', '12', '22')
    os.makedirs(day, exist_ok=True)
    stem = os.path.join(day, f'{tgid}-{start / 1000:.3f}_774631250.0-call_{num}')
    details = {'call_num': num, 'freq': 774631250, 'start_time': start // 1000, 'start_time_ms': start,
               'encrypted': encrypted, 'call_length': length_ms // 1000, 'call_length_ms': length_ms,
               'talkgroup': tgid, 'srcList': [{'src': 5923345, 'tag': '', 'tag_ota': 'Kenton op08'},
                                              {'src': 5900001, 'tag': '', 'tag_ota': ''}]}
    details.update(changes)
    with open(stem + '.json', 'w') as f:
        json.dump(details, f)
    if finish and not encrypted:
        finish_call(folder, stem)
    return stem


def finish_call(folder, stem):
    with open(stem + '.wav', 'wb') as f:
        f.write(b'RIFF' + bytes(4000))
    with open(stem + '.m4a', 'wb') as f:
        f.write(b'\0\0\0\x20ftypM4A ' + bytes(2000))
    for ext in ('.wav', '.json', '.m4a'):      # the order in which it passes them
        shutil.move(stem + ext, os.path.join(folder, 'done'))


def files_left(folder):
    return sorted(name for sub in ('rec', 'done') for _, _, names in os.walk(os.path.join(folder, sub)) for name in names)


class TuningTest(unittest.TestCase):
    def test_one_dongle_covers_as_much_traffic_as_it_can(self):
        centre = p25.choose_centre([774156250], {774631250: 30, 773406250: 5, 770618750: 20, 771268750: 1})
        covered = [f for f in KENTON if p25.covers(centre, f)]
        self.assertEqual(covered, [774156250, 774631250, 773406250])

    def test_control_channel_is_covered_even_when_the_traffic_is_elsewhere(self):
        centre = p25.choose_centre([774156250], {770618750: 1000})
        self.assertTrue(p25.covers(centre, 774156250))

    def test_centre_stays_off_every_channel(self):
        # the dongle has a constant false signal in the middle of what it receives
        for channels in ([772000000], KENTON, CAMPBELL, [772000000, 773000000, 774000000]):
            centre = p25.choose_centre(channels[:1], {c: 1 for c in channels})
            self.assertGreaterEqual(min(abs(centre - c) for c in channels), 20000, channels)

    def test_every_control_channel_gets_a_try_and_the_last_good_tower_goes_first(self):
        plans = p25.survey_plans(system(), {}, None)
        self.assertEqual(plans[0].site_id, 'kenton')
        for site, channels in (('kenton', KENTON), ('campbell', CAMPBELL)):
            tried = {c for p in plans if p.site_id == site for c in p.control_channels}
            self.assertEqual(tried, set(channels))
        self.assertLessEqual(len(plans), 4)
        self.assertEqual(p25.survey_plans(system(), {}, 'campbell')[0].site_id, 'campbell')

    def test_known_traffic_shapes_the_plan(self):
        plan = p25.survey_plans(system(), {'campbell': {'771581250': 50}}, 'campbell')[0]
        self.assertTrue(p25.covers(plan.centre, 771581250))


class RecorderFilesTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)

    def test_config_for_trunk_recorder(self):
        plan = p25.survey_plans(system(), {}, None)[0]
        run = p25.write_recorder_config(self.folder, plan, system()['talkgroups'], device_index=1, bias_tee=True)
        with open(os.path.join(self.folder, 'config.json'), 'rb') as f:
            data = f.read()
        self.assertEqual(run, p25.run_id(data))
        settings = json.loads(data)
        source, radio = settings['sources'][0], settings['systems'][0]
        self.assertEqual(source['device'], 'rtl=1,buflen=65536,bias=1')
        self.assertEqual((source['center'], source['rate']), (plan.centre, 2400000))
        self.assertEqual(radio['control_channels'], plan.control_channels)
        self.assertEqual(radio['type'], 'p25')
        self.assertEqual((radio['uploadScript'], radio['compressWav']), ('mv -t /app/done', True))
        with open(os.path.join(self.folder, os.path.basename(radio['talkgroupsFile']))) as f:
            rows = f.read().splitlines()
        self.assertEqual(rows, ['Decimal,Mode,Description,Priority', '7,D,7,-1'])

    def test_unchanged_settings_do_not_restart_the_recorder(self):
        plan = p25.survey_plans(system(), {}, None)[0]
        args = (self.folder, plan, system()['talkgroups'], 0, False)
        first = p25.write_recorder_config(*args)
        stamp = os.stat(os.path.join(self.folder, 'config.json')).st_mtime_ns
        self.assertEqual(p25.write_recorder_config(*args), first)
        self.assertEqual(os.stat(os.path.join(self.folder, 'config.json')).st_mtime_ns, stamp)
        changed = p25.write_recorder_config(self.folder, plan, [], 0, False)
        self.assertNotEqual(changed, first)
        lists = [n for n in os.listdir(self.folder) if n.endswith('.csv')]
        self.assertEqual(len(lists), 1, 'old talkgroup lists pile up')

    def test_log_lines(self):
        r = p25.Reception()
        for line in '''[2026-12-23 03:54:13.669568] (info)   [p25]\tDecoding System ID 978 WACN: BEE00 NAC: 972
[2026-12-23 03:54:15.016402] (info)   [p25]\tfreq: 774.631250 MHz\tControl Channel Message Decode Rate: 9/sec, count:  28
\x1b[0m[2026-12-23 03:54:18.016402] (info)   [p25]\tfreq: 774.631250 MHz\tControl Channel Message Decode Rate: 41/sec, count:  123\x1b[0m
[2026-12-23 03:54:13.209764] (error)   [p25]\t0C\tTG:      30005\tFreq:   0.000000 MHz\tNot Recording: no source covering Freq
[2026-12-23 03:54:13.282549] (error)   [p25]\t1C\tTG:       4500\tFreq: 770.618750 MHz\tNot Recording: no source covering Freq
[2026-12-23 03:54:13.982549] (error)   [p25]\t1C\tTG:       4500\tFreq: 770.618750 MHz\tNot Recording: no source covering Freq
[2026-12-23 03:55:46.282182] (info)   [p25]\t22C\tTG:      10004\tFreq: 771.581250 MHz\tNot Recording: ENCRYPTED - src: 1927302
nonsense'''.splitlines():
            r.feed(line)
        self.assertEqual((r.wacn, r.sysid, r.control_channel, list(r.rates)), ('BEE00', '978', 774631250, [9, 41]))
        self.assertEqual(r.missed, Counter({770618750: 1}))
        self.assertEqual(r.encrypted, Counter({10004: 1}))
        self.assertEqual(r.heard, Counter({30005: 1, 4500: 1}))


class CallsTest(unittest.TestCase):
    """Finished calls in the folder, against a stand-in server."""

    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.server = FakeServer().__enter__()
        self.addCleanup(self.server.__exit__)
        self.server.radio_system = system()
        os.environ['STATE_DIRECTORY'] = self.folder
        self.uploader = Uploader(self.server.url)
        self.uploader.register('x', radio={'mode': 'p25'})
        self.calls = p25.CallBox(self.folder, self.uploader)
        self.calls.ignored = {7}

    def go(self):
        self.calls.collect()
        return self.calls.send()

    def test_call_is_uploaded_and_deleted(self):
        write_call(self.folder)
        self.assertIsNone(self.go())
        (details, name, audio), = self.server.calls
        self.assertEqual((details['tgid'], details['duration_secs'], details['frequency_hz'], details['encrypted']),
                         (30000, 8.44, 774631250, False))
        self.assertAlmostEqual(details['started_at'], time.time() - 5, delta=2)
        self.assertEqual(details['radios'], [{'id': 5923345, 'name': 'Kenton op08'}, {'id': 5900001, 'name': ''}])
        self.assertEqual((name, audio[4:8], len(audio)), ('call.m4a', b'ftyp', 2012))
        self.assertEqual(files_left(self.folder), [])
        self.assertEqual(self.calls.heard, Counter({30000: 1}))

    def test_call_is_left_alone_while_its_audio_is_being_made(self):
        # On a Raspberry Pi the audio is ready a second or more after the details
        stem = write_call(self.folder, finish=False)
        self.go()
        self.assertEqual(files_left(self.folder), [os.path.basename(stem) + '.json'])
        self.assertEqual(self.calls.heard, Counter())
        finish_call(self.folder, stem)
        self.go()
        self.assertEqual(len(self.server.calls), 1)
        self.assertEqual(self.calls.heard, Counter({30000: 1}))
        self.assertEqual(files_left(self.folder), [])

    def test_call_that_is_still_being_moved_is_left_alone(self):
        stem = write_call(self.folder)
        audio = os.path.join(self.folder, 'done', os.path.basename(stem) + '.m4a')
        os.rename(audio, stem + '.m4a')
        self.go()
        self.assertEqual((self.server.calls, len(files_left(self.folder))), ([], 3))
        os.rename(stem + '.m4a', audio)
        self.go()
        self.assertEqual(len(self.server.calls), 1)

    def test_leftovers_of_failed_calls_are_removed(self):
        stem = write_call(self.folder, finish=False)
        for name in (stem + '.json', os.path.join(self.folder, 'done', 'x.wav')):
            open(name, 'a').close()
            os.utime(name, (time.time() - 7200,) * 2)
        self.go()
        self.assertEqual(files_left(self.folder), [])

    def test_what_is_never_uploaded(self):
        write_call(self.folder, tgid=10000, encrypted=1, num=3, start_time_ms=0, length_ms=0)
        write_call(self.folder, tgid=10001, encrypted=1, num=4)
        write_call(self.folder, tgid=7, num=5)
        write_call(self.folder, tgid=30000, length_ms=400, num=6)
        write_call(self.folder, tgid=30000, age=16 * 60, num=8)
        self.go()
        self.assertEqual(self.server.calls, [])
        self.assertEqual(files_left(self.folder), [])
        self.assertEqual(self.calls.encrypted, Counter({10000: 1, 10001: 1}))
        self.assertEqual(self.calls.heard, Counter({30000: 2, 7: 1}))

    def test_calls_wait_while_the_server_is_away(self):
        write_call(self.folder, age=20, num=1)
        write_call(self.folder, age=10, num=2)
        self.server.fail_calls = [503]
        self.assertIsNone(self.go())
        self.assertEqual(self.server.calls, [])
        self.assertEqual(len(files_left(self.folder)), 6)
        self.assertIsNone(self.go(), 'must not hammer a server that has just failed')
        self.assertEqual(self.server.calls, [])
        self.calls.hold_until = 0
        self.go()
        self.assertEqual(len(self.server.calls), 2)
        self.assertEqual(files_left(self.folder), [])

    def test_waiting_calls_cannot_fill_the_disk(self):
        for n in range(6):
            write_call(self.folder, age=60 - n, num=n)
        self.calls.max_bytes = 13000        # two calls of about 6.4 kB
        self.server.fail_calls = [503]
        self.go()
        left = {name.split('call_')[1].split('.')[0] for name in files_left(self.folder)}
        self.assertEqual(left, {'4', '5'}, 'the newest calls should be kept')

    def test_a_call_the_server_fails_on_does_not_hold_up_the_others(self):
        write_call(self.folder, tgid=1, age=60, num=1)
        write_call(self.folder, tgid=2, age=30, num=2)
        self.server.fail_calls = [503]
        self.go()
        self.calls.hold_until = 0
        self.go()
        self.assertEqual([c[0]['tgid'] for c in self.server.calls], [2, 1])

    def test_refused_call_is_dropped_and_the_next_one_sent(self):
        write_call(self.folder, age=20, num=1)
        write_call(self.folder, age=10, num=2)
        self.server.fail_calls = [400]
        self.go()
        self.assertEqual(len(self.server.calls), 1)
        self.assertEqual(files_left(self.folder), [])

    def test_unknown_key_means_register_again(self):
        write_call(self.folder)
        for status in (401, 409):
            self.server.fail_calls = [status]
            self.assertEqual(self.go(), 'reregister')
        self.assertEqual(len(files_left(self.folder)), 3, 'the call is still wanted afterwards')

    def test_talkgroup_the_server_does_not_want_is_not_sent_again(self):
        self.server.call_answers[42] = 'ignored'
        for n in range(3):
            write_call(self.folder, tgid=42, num=n, age=10 - n)
        self.go()
        self.assertEqual(len(self.server.calls), 1)
        self.assertEqual(files_left(self.folder), [])
        self.assertEqual(self.calls.heard, Counter({42: 3}))

    def test_half_written_details_are_left_for_later(self):
        stem = write_call(self.folder, tgid=10000, encrypted=1)
        with open(stem + '.json') as f:
            whole = f.read()
        for text, encrypted in ((whole[:100], Counter()), (whole, Counter({10000: 1}))):
            with open(stem + '.json', 'w') as f:
                f.write(text)
            self.go()
            self.assertEqual(self.calls.encrypted, encrypted)
        self.assertEqual(files_left(self.folder), [])


class FakeRecorder(threading.Thread):
    """Does what run_p25.py and Trunk Recorder do together: one log per config."""

    def __init__(self, folder, logs, towers, identity='978'):
        super().__init__(daemon=True)
        self.folder, self.logs, self.towers, self.identity = folder, logs, towers, identity
        self.runs = []
        self.done = threading.Event()

    def run(self):
        run = settings = None
        while not self.done.wait(0.02):
            try:
                with open(os.path.join(self.folder, 'config.json'), 'rb') as f:
                    data = f.read()
            except FileNotFoundError:
                continue
            if p25.run_id(data) != run:
                run, settings = p25.run_id(data), json.loads(data)
                self.runs.append(settings)
                open(os.path.join(self.logs, run + '.log'), 'w').close()
            channel, rate = 0, 0
            for channel in settings['systems'][0]['control_channels']:
                rate = self.towers.get(channel, 0)
                if rate:
                    break
            with open(os.path.join(self.logs, run + '.log'), 'a') as f:
                if rate:
                    f.write(f'[t] (info)   [p25]\tDecoding System ID {self.identity} WACN: BEE00 NAC: 972\n')
                f.write(f'[t] (info)   [p25]\tfreq: {channel / 1e6:.6f} MHz\t'
                        f'Control Channel Message Decode Rate: {rate}/sec, count:  {rate * 3}\n')


class WholeNodeTest(unittest.TestCase):
    TIMES = {'TICK_SECONDS': 0.02, 'HEARTBEAT_SECONDS': 0.1, 'REPORT_SECONDS': 0.2, 'RETRY_SECONDS': 0.1,
             'NO_SIGNAL_SECONDS': 0.3, 'RECORDER_START_SECONDS': 3, 'RECENTRE_SECONDS': 0.3,
             'FIRST_RECENTRE_SECONDS': 0.3}

    def setUp(self):
        self.folder, self.logs = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.addCleanup(shutil.rmtree, self.logs, True)
        self.data = os.path.join(self.folder, 'p25')
        os.mkdir(self.data)
        os.environ['STATE_DIRECTORY'] = self.folder
        old = {k: getattr(p25, k) for k in [*self.TIMES, 'LOG_FOLDER']}
        self.addCleanup(lambda: [setattr(p25, k, v) for k, v in old.items()])
        for k, v in self.TIMES.items():
            setattr(p25, k, v)
        p25.LOG_FOLDER = self.logs
        self.server = FakeServer().__enter__()
        self.addCleanup(self.server.__exit__)
        self.server.radio_system = system()

    def start(self, towers, radio=None, **recorder):
        self.recorder = FakeRecorder(self.data, self.logs, towers, **recorder)
        self.recorder.start()
        self.addCleanup(self.recorder.done.set)
        settings = config.Config(server=config.ServerConfig(), node=config.NodeConfig(device_index=1),
                                 radio=radio or config.RadioConfig(mode='p25', system_id='sys_1'))
        self.stop = threading.Event()
        self.worker = threading.Thread(target=p25.run, args=(settings, Uploader(self.server.url), 'x', self.stop))
        self.worker.start()
        self.addCleanup(self.finish)

    def finish(self):
        self.stop.set()
        self.worker.join(10)
        self.assertFalse(self.worker.is_alive(), 'the node did not stop when asked to')

    def until(self, condition, seconds=10):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, 'gave up waiting')
            time.sleep(0.02)

    def test_finds_the_tower_and_uploads_calls(self):
        self.start({772556250: 41})
        self.until(lambda: self.server.reports and self.server.reports[-1]['decode_rate'] == 41)
        self.assertEqual(self.server.requests[0]['radio_system_id'], 'sys_1')
        self.assertIn(772556250, self.recorder.runs[-1]['systems'][0]['control_channels'])
        write_call(self.data)
        write_call(self.data, tgid=10000, encrypted=1, num=2)
        self.until(lambda: len(self.server.calls) == 1)
        heard = lambda: Counter({h['tgid']: h['calls'] + h['encrypted'] for r in self.server.reports for h in r['heard']})
        self.until(lambda: heard() == Counter({30000: 1, 10000: 1}))
        self.assertEqual({k: self.server.reports[-1][k] for k in ('site_id', 'wacn', 'sysid')},
                         {'site_id': 'campbell', 'wacn': 'BEE00', 'sysid': '978'})
        self.until(lambda: p25.load_status().get('tower') == 'Campbell')
        # The next start goes straight to the tower that worked
        self.assertEqual(config.load_state()['p25_site'], 'campbell')

    def test_nothing_is_uploaded_from_another_system(self):
        self.start({774156250: 41, 772556250: 41}, identity='123')
        write_call(self.data)
        self.until(lambda: len(self.recorder.runs) >= 4 and self.server.registrations >= 2)
        self.assertEqual(self.server.calls, [])
        self.assertIn('different', p25.load_status()['problem'])

    def test_no_signal_keeps_trying_and_says_so(self):
        self.start({})
        self.until(lambda: self.server.registrations >= 2)
        self.assertTrue(self.worker.is_alive())
        self.assertEqual(self.server.reports[-1]['decode_rate'], 0)
        self.assertIn('No tower', p25.load_status()['problem'])

    def test_recorder_that_does_not_start_is_reported(self):
        p25.RECORDER_START_SECONDS = 0.2
        self.start({774156250: 41})
        self.recorder.done.set()
        self.recorder.join()
        self.until(lambda: 'scannerintel-p25' in p25.load_status().get('problem', ''))
        self.assertTrue(self.worker.is_alive())

    def test_admin_decision_reaches_the_recorder(self):
        self.start({774156250: 41})
        self.until(lambda: self.server.reports)
        runs = len(self.recorder.runs)
        self.server.radio_system = system(version='v2', talkgroups=[{'tgid': 30000, 'name': '', 'state': 'ignored'}])
        self.until(lambda: len(self.recorder.runs) > runs)
        write_call(self.data, tgid=30000, num=1)
        write_call(self.data, tgid=30001, num=2)
        self.until(lambda: self.server.calls and not files_left(self.data))
        self.assertEqual([c[0]['tgid'] for c in self.server.calls], [30001])

    def test_small_admin_changes_do_not_interrupt_reception(self):
        p25.FIRST_RECENTRE_SECONDS = 600
        self.start({774156250: 41})
        self.until(lambda: self.server.reports and self.server.reports[-1]['site_id'] == 'kenton')
        runs, reports = len(self.recorder.runs), len(self.server.reports)
        changed = system(version='v2', county='Kenton', talkgroups=[
            {'tgid': 30000, 'name': 'Renamed', 'state': 'enabled'}, {'tgid': 30005, 'name': 'New', 'state': 'enabled'},
            {'tgid': 7, 'name': '', 'state': 'ignored'}, {'tgid': 8, 'name': '', 'state': 'ignored'}])
        changed['sites'].reverse()
        changed['sites'][1]['name'] = 'Kenton County'
        self.server.radio_system = changed
        self.until(lambda: len(self.server.reports) > reports + 3)
        self.assertEqual(len(self.recorder.runs), runs)
        write_call(self.data, tgid=8, num=1)        # newly ignored ones stop at once all the same
        write_call(self.data, tgid=30005, num=2)
        self.until(lambda: self.server.calls and not files_left(self.data))
        self.assertEqual([c[0]['tgid'] for c in self.server.calls], [30005])

    def test_calls_do_not_pile_up_while_there_is_nothing_to_do_with_them(self):
        p25.WAIT_STEP_SECONDS = 0.05
        p25.NO_SYSTEM_SECONDS = 600
        self.server.radio_system = None
        self.start({774156250: 41})
        self.until(lambda: self.server.registrations)
        write_call(self.data, num=1)
        self.until(lambda: not files_left(self.data))
        self.assertEqual((self.server.calls, self.server.registrations), ([], 1))

    def test_calls_are_kept_while_the_server_cannot_be_reached(self):
        p25.WAIT_STEP_SECONDS = 0.05
        self.start({774156250: 41})
        self.until(lambda: self.server.reports and self.server.reports[-1]['site_id'] == 'kenton')
        self.server.fail_register = 1000
        self.server.fail_calls = [401]      # makes it register again
        write_call(self.data, num=1)
        self.until(lambda: 'Could not register' in p25.load_status()['problem'])
        write_call(self.data, num=2)
        time.sleep(0.3)
        self.assertEqual(self.server.calls, [])
        self.server.fail_register = 0
        self.until(lambda: len(self.server.calls) == 2)

    def test_moves_to_cover_more_traffic(self):
        self.start({772556250: 41})
        self.until(lambda: self.server.reports and self.server.reports[-1]['site_id'] == 'campbell')
        before = self.recorder.runs[-1]['sources'][0]['center']
        self.assertFalse(p25.covers(before, 770618750))
        self.miss_calls(40)
        self.until(lambda: p25.covers(self.recorder.runs[-1]['sources'][0]['center'], 770618750))
        self.assertTrue(p25.covers(self.recorder.runs[-1]['sources'][0]['center'], 772556250))

    def miss_calls(self, count, mhz='770.618750'):
        newest = max(os.listdir(self.logs), key=lambda n: os.path.getmtime(os.path.join(self.logs, n)))
        with open(os.path.join(self.logs, newest), 'a') as f:
            for n in range(count):
                f.write(f'[t] (error)   [p25]\t{n}C\tTG:       4500\tFreq: {mhz} MHz\t'
                        'Not Recording: no source covering Freq\n')

    def test_moves_soon_when_it_misses_every_call(self):
        p25.FIRST_RECENTRE_SECONDS, p25.RECENTRE_SECONDS = 0.2, 600
        self.start({772556250: 41})
        self.until(lambda: self.server.reports and self.server.reports[-1]['site_id'] == 'campbell')
        self.miss_calls(6)
        self.until(lambda: p25.covers(self.recorder.runs[-1]['sources'][0]['center'], 770618750))

    def test_a_few_missed_calls_are_no_reason_to_move(self):
        p25.FIRST_RECENTRE_SECONDS = 0.1
        self.start({772556250: 41})
        self.until(lambda: self.server.reports and self.server.reports[-1]['site_id'] == 'campbell')
        runs = len(self.recorder.runs)
        write_call(self.data)       # on a channel it does cover
        self.until(lambda: self.server.calls)
        self.miss_calls(6)
        time.sleep(1)
        self.assertEqual(len(self.recorder.runs), runs)

    def test_system_typed_in_by_hand_is_sent_once(self):
        typed = config.RadioConfig(mode='p25', system={'name': 'Mine', 'county': 'X', 'state': 'KY',
                                                       'control_channels': [774156250]})
        self.start({774156250: 41}, radio=typed)
        self.until(lambda: self.server.reports)
        self.assertEqual(self.server.requests[0]['radio_system']['name'], 'Mine')
        self.finish()
        self.start({774156250: 41}, radio=typed)
        self.until(lambda: len(self.server.requests) == 2)
        self.assertEqual(self.server.requests[1].get('radio_system_id'), 'sys_1')
        self.assertNotIn('radio_system', self.server.requests[1])


if __name__ == '__main__':
    unittest.main()
