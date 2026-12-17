"""Mapping from another computer: map_leds.py serve/receive-map on the Pi, tools/map_remote.py here.

The "Pi" is a local Python process running the real `serve` loop with a stand-in
strip, talked to through the same pipes ssh would give.
"""

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import numpy

from support import REPO

sys.path.insert(0, os.path.join(REPO, 'tools'))
import led_interface as li  # noqa: E402
import map_leds  # noqa: E402
import map_remote  # noqa: E402
from test_map_leds import load_module, photo, true_position  # noqa: E402

TOOLS = os.path.join(REPO, 'tools')

# Runs the real serve loop with a strip that writes what it shows to a JSON file:
# a list of frames, each the {led: level} of the LEDs that are on.
STAND_IN = textwrap.dedent('''
    import argparse, json, sys
    sys.path.insert(0, {tools!r})
    import map_leds

    class FileStrip(map_leds.Strip):
        def __init__(self, port):
            self.frames = []
        def show(self, levels):
            self.frames.append({{int(i): int(levels[i]) for i in levels.nonzero()[0]}})
            with open({out!r}, 'w') as fd:
                json.dump(self.frames, fd)
        def close(self):
            self.off()
            self.frames.append('closed')
            with open({out!r}, 'w') as fd:
                json.dump(self.frames, fd)

    sys.exit(map_leds.serve(argparse.Namespace(stop_lights=False, port='x'), strip_factory=FileStrip))
''')


class RecordingStrip(map_leds.Strip):
    def __init__(self, port):
        self.frames = []
        self.closed = False

    def show(self, levels):
        self.frames.append(bytes(numpy.asarray(levels, dtype=numpy.uint8)))

    def close(self):
        self.closed = True


def run_serve(lines, stop_lights=False, strip_factory=RecordingStrip):
    """Runs serve on the given input lines; returns (exit status, answers, the strip)."""
    made = []

    def factory(port):
        made.append(strip_factory(port))
        return made[0]

    out = io.StringIO()
    status = map_leds.serve(argparse.Namespace(stop_lights=stop_lights, port='x'),
                            io.StringIO(''.join(line + '\n' for line in lines)), out, factory)
    return status, out.getvalue().splitlines(), (made[0] if made else None)


class ServeTest(unittest.TestCase):

    def test_shows_frames_and_answers_each(self):
        levels = bytes([0] * (li.NUM_LEDS - 1) + [120])
        status, answers, strip = run_serve(['show ' + levels.hex(), 'show ' + levels.hex(), 'quit'])
        self.assertEqual(status, 0)
        self.assertEqual(answers, ['ready {} {}'.format(li.NUM_LEDS, li.MAX_COLOR), 'ok', 'ok'])
        self.assertEqual(strip.frames, [levels, levels])
        self.assertTrue(strip.closed)

    def test_bad_lines_get_an_error_and_are_skipped(self):
        too_bright = bytes([li.MAX_COLOR + 1] * li.NUM_LEDS).hex()
        status, answers, strip = run_serve(['blink 3', 'show zz', 'show 00', 'show ' + too_bright])
        self.assertEqual(status, 0)
        self.assertEqual(len(answers), 5)
        self.assertTrue(all(a.startswith('error ') for a in answers[1:]), answers)
        self.assertEqual(strip.frames, [])
        self.assertTrue(strip.closed)       # end of input: let the Arduino go

    def test_says_so_when_the_arduino_is_busy(self):
        def busy(port):
            raise SystemExit(1)
        status, answers, _ = run_serve(['quit'], strip_factory=busy)
        self.assertEqual(status, 1)
        self.assertEqual(len(answers), 1)
        self.assertTrue(answers[0].startswith("error Couldn't open the Arduino"))

    def test_stops_and_restarts_running_lights(self):
        with mock.patch.object(map_leds, 'lights_active', return_value=True), \
                mock.patch.object(map_leds, 'set_lights') as set_lights:
            run_serve(['quit'], stop_lights=True)
        self.assertEqual([c.args for c in set_lights.call_args_list], [('stop',), ('start',)])

    def test_leaves_stopped_lights_alone(self):
        with mock.patch.object(map_leds, 'lights_active', return_value=False), \
                mock.patch.object(map_leds, 'set_lights') as set_lights:
            run_serve(['quit'], stop_lights=True)
        set_lights.assert_not_called()

    def test_reports_when_it_cant_stop_the_lights(self):
        with mock.patch.object(map_leds, 'lights_active', return_value=True), \
                mock.patch.object(map_leds, 'set_lights', side_effect=map_leds.MapError('no sudo')):
            status, answers, strip = run_serve(['quit'], stop_lights=True)
        self.assertEqual((status, answers, strip), (1, ['error no sudo'], None))


class FakeCamera:
    """Photographs whichever LED the stand-in Pi says it's showing."""

    def __init__(self, frames_path):
        self.frames_path = frames_path
        self.rng = numpy.random.default_rng(5)

    def take(self):
        frames = []
        if os.path.exists(self.frames_path):
            with open(self.frames_path) as fd:
                frames = json.load(fd)
        lit = frames[-1] if frames and frames[-1] != 'closed' else {}
        spot = true_position(int(next(iter(lit)))) if len(lit) == 1 else None
        return photo(spot, self.rng)

    def close(self):
        pass


class RemoteTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.frames_path = os.path.join(self.tmp.name, 'frames.json')
        script = os.path.join(self.tmp.name, 'stand_in.py')
        with open(script, 'w') as fd:
            fd.write(STAND_IN.format(tools=TOOLS, out=self.frames_path))
        self.command = [sys.executable, script]

    def frames(self):
        with open(self.frames_path) as fd:
            return json.load(fd)

    def test_lights_one_led_at_a_time_and_turns_off_at_the_end(self):
        strip = map_remote.RemoteStrip(self.command)
        strip.one(7, 90)
        strip.off()
        strip.close()
        self.assertEqual(strip.process.returncode, 0)
        self.assertEqual(self.frames(), [{'7': 90}, {}, {}, 'closed'])

    def test_an_error_from_the_pi_is_raised(self):
        # A Pi that can't open its Arduino answers with an error instead of "ready".
        script = os.path.join(self.tmp.name, 'busy.py')
        with open(script, 'w') as fd:
            fd.write('print("error Couldn\'t open the Arduino"); import sys; sys.exit(1)\n')
        with self.assertRaisesRegex(map_leds.MapError, "Couldn't open the Arduino"):
            map_remote.RemoteStrip([sys.executable, script])

    def test_a_pi_on_another_branch_is_refused(self):
        with mock.patch.object(map_remote.li, 'NUM_LEDS', li.NUM_LEDS + 1), \
                self.assertRaisesRegex(map_leds.MapError, 'same branch'):
            map_remote.RemoteStrip(self.command)

    def test_a_dropped_connection_is_raised(self):
        script = os.path.join(self.tmp.name, 'gone.py')
        with open(script, 'w') as fd:
            fd.write('import sys; sys.exit(255)\n')
        with self.assertRaisesRegex(map_leds.MapError, 'closed the connection'):
            map_remote.RemoteStrip([sys.executable, script])

    def test_scan_and_build_through_the_pi(self):
        out = os.path.join(self.tmp.name, 'scan')
        leds = list(range(40, 100))

        def hardware(args, progress):
            return map_remote.RemoteStrip(self.command), FakeCamera(self.frames_path)

        args = argparse.Namespace(leds=leds, level=120, out=out, camera='0', exposure=None, source='remote')
        map_leds.scan(args, hardware=hardware)
        self.assertEqual(self.frames()[-1], 'closed')
        with open(os.path.join(out, 'scan.json')) as fd:
            self.assertEqual(json.load(fd)['scans'][0]['from'], 'remote')

        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(map_remote, 'show_file'):
            map_remote.build_here(out, 'dark')
        new_map = load_module(os.path.join(out, 'map.py'))
        self.assertEqual(sorted(new_map.index_coord_map), leds)
        for led in leds:
            x, y = new_map.index_coord_map[led]
            tx, ty = true_position(led)
            self.assertLessEqual(numpy.hypot(x - tx, y - ty), 1.5, led)


class IgnoreTest(unittest.TestCase):

    def test_an_ignored_area_cant_hide_the_led(self):
        # A flickering TV is brighter than the LED, but inside the ignored area.
        with tempfile.TemporaryDirectory() as scan:
            rng = numpy.random.default_rng(7)
            photo(rng=rng).save(os.path.join(scan, 'dark_000.jpg'), quality=95)
            for led in range(6):
                image = photo(true_position(led + 100), rng)
                image.paste((255, 255, 255), (0, 0, 30, 30))      # the TV, lit up
                image.save(os.path.join(scan, 'led_{:03d}.jpg'.format(led)), quality=95)
            args = argparse.Namespace(scan=scan, hidden='dark', map=os.path.join(scan, 'map.py'),
                                      ignore=[map_leds.parse_box('0,0,40,40')])
            map_leds.build(args)
            found = load_module(args.map).index_coord_map
        self.assertEqual(sorted(found), list(range(6)))
        for led, (x, y) in found.items():
            tx, ty = true_position(led + 100)
            self.assertLessEqual(numpy.hypot(x - tx, y - ty), 1.5)

    def test_hidden_by_hand_are_guessed_between_neighbours(self):
        with tempfile.TemporaryDirectory() as scan:
            rng = numpy.random.default_rng(8)
            photo(rng=rng).save(os.path.join(scan, 'dark_000.jpg'), quality=95)
            for led in range(6):
                spot = (200, 150) if led == 3 else true_position(led + 100)   # 3: a reflection
                photo(spot, rng).save(os.path.join(scan, 'led_{:03d}.jpg'.format(led)), quality=95)
            args = argparse.Namespace(scan=scan, hidden='guess', map=os.path.join(scan, 'map.py'), hide=[3])
            map_leds.build(args)
            new_map = load_module(args.map)
        self.assertIn(3, new_map.hidden_leds)
        expected = numpy.add(true_position(102), true_position(104)) / 2
        self.assertLessEqual(numpy.hypot(*numpy.subtract(new_map.index_coord_map[3], expected)), 1.5)

    def test_parse_box(self):
        self.assertEqual(map_leds.parse_box('0,180,95,680'), (0, 180, 95, 680))
        for bad in ('1,2,3', '5,5,1,9', 'a,b,c,d'):
            with self.subTest(bad=bad), self.assertRaises(argparse.ArgumentTypeError):
                map_leds.parse_box(bad)


class ReceiveMapTest(unittest.TestCase):

    def test_puts_the_map_in_place_and_keeps_the_old_one(self):
        with tempfile.TemporaryDirectory() as repo:
            with open(os.path.join(repo, 'map.py'), 'w') as fd:
                fd.write('index_coord_map = {0: (1, 2)}\n')
            sent = b'hidden_leds = []\r\nindex_coord_map = {0: (5, 6), 1: (7, 8)}\r\n'
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                map_leds.receive_map(argparse.Namespace(restart_lights=False), io.BytesIO(sent), repo)
            self.assertIn('2 LEDs', printed.getvalue())
            self.assertEqual(load_module(os.path.join(repo, 'map.py')).index_coord_map, {0: (5, 6), 1: (7, 8)})
            self.assertEqual(load_module(os.path.join(repo, 'map.py.old')).index_coord_map, {0: (1, 2)})
            self.assertEqual(sorted(os.listdir(repo)), ['map.py', 'map.py.old'])

    def test_an_empty_or_broken_map_changes_nothing(self):
        with tempfile.TemporaryDirectory() as repo:
            with open(os.path.join(repo, 'map.py'), 'w') as fd:
                fd.write('index_coord_map = {0: (1, 2)}\n')
            for sent in (b'', b'index_coord_map = {}\n', b'index_coord_map = {\n'):
                with self.subTest(sent=sent), self.assertRaises((map_leds.MapError, SyntaxError)):
                    map_leds.receive_map(argparse.Namespace(restart_lights=False), io.BytesIO(sent), repo)
            self.assertEqual(load_module(os.path.join(repo, 'map.py')).index_coord_map, {0: (1, 2)})
            self.assertEqual(os.listdir(repo), ['map.py'])


class CommandTest(unittest.TestCase):

    def test_pi_command_quotes_its_arguments(self):
        self.assertEqual(map_remote.pi_command('/opt/led strips', 'serve', '--stop-lights'),
                         "cd '/opt/led strips' && exec venv/bin/python tools/map_leds.py serve --stop-lights")

    def test_ssh_has_no_terminal_and_notices_a_dead_connection(self):
        command = map_remote.ssh('krakos@pi.local', 'true')
        self.assertEqual(command[:2], ['ssh', '-T'])
        self.assertIn('ServerAliveInterval=10', command)
        self.assertEqual(command[-2:], ['krakos@pi.local', 'true'])

    def test_wsl_gets_the_address_looked_up_here(self):
        with mock.patch.object(map_remote.socket, 'gethostbyname', return_value='192.168.1.219'):
            command = map_remote.ssh('krakos@pi.local', 'true', 'wsl')
        self.assertEqual(command[:4], ['wsl', '-e', 'ssh', '-T'])
        self.assertEqual(command[-2:], ['krakos@192.168.1.219', 'true'])
        self.assertEqual(map_remote.ssh('pi.krakos.net', 'true', 'wsl')[-2], 'pi.krakos.net')


if __name__ == '__main__':
    unittest.main()
