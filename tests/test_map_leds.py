"""tools/map_leds.py: finding LEDs in photos and writing map.py, with made-up scan photos."""

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest

import numpy
from PIL import Image

from support import REPO

sys.path.insert(0, os.path.join(REPO, 'tools'))
import led_interface as li  # noqa: E402
import map_leds  # noqa: E402

SIZE = (240, 180)
HIDDEN = set(range(200, 230)) | {0, 1, li.NUM_LEDS - 1}     # behind the tree: never light up in the photos
REFLECTION = 300                                 # shows up far away from its neighbours


def true_position(led):
    """LEDs wound around a cone: narrow at the top, wide at the bottom (the same cone
    whatever NUM_LEDS is, so the spacing the reflection test relies on stays put)."""
    t = led / 500
    return 120 + (10 + 90 * t) * numpy.sin(t * 40), 10 + 160 * t


def photo(spot=None, rng=None):
    rng = rng or numpy.random.default_rng(0)
    pixels = rng.normal(20, 3, SIZE[::-1])        # a dim room with sensor noise
    if spot is not None:                          # a lit LED: a small bright blob
        x, y = spot
        top, left = int(y) - 8, int(x) - 8
        rows, cols = numpy.mgrid[top:top + 17, left:left + 17]
        pixels[top:top + 17, left:left + 17] += 200 * numpy.exp(-((cols - x) ** 2 + (rows - y) ** 2) / (2 * 1.5 ** 2))
    gray = numpy.clip(pixels, 0, 255).astype(numpy.uint8)
    return Image.fromarray(numpy.stack([gray] * 3, axis=2))


def load_module(path):
    loader = importlib.machinery.SourceFileLoader('test_map', path)   # also for map.py.old
    spec = importlib.util.spec_from_file_location('test_map', path, loader=loader)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FindSpotTest(unittest.TestCase):

    def test_finds_the_centre_of_a_spot(self):
        dark = map_leds.brightness(photo(rng=numpy.random.default_rng(1)))
        lit = map_leds.brightness(photo((100.3, 50.6), numpy.random.default_rng(2)))
        x, y, _ = map_leds.find_spot(lit, dark)
        self.assertAlmostEqual(x, 100.3, delta=0.5)
        self.assertAlmostEqual(y, 50.6, delta=0.5)

    def test_noise_alone_is_not_an_led(self):
        dark = map_leds.brightness(photo(rng=numpy.random.default_rng(1)))
        lit = map_leds.brightness(photo(rng=numpy.random.default_rng(2)))
        self.assertIsNone(map_leds.find_spot(lit, dark))


class BuildTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state = os.path.join(cls.tmp.name, 'state')          # like /var/lib/led-map
        scan = cls.scan = os.path.join(cls.state, 'scans', '2026-12-01_200000')
        os.makedirs(scan)
        rng = numpy.random.default_rng(3)
        for led in range(0, li.NUM_LEDS, map_leds.DARK_EVERY):
            photo(rng=rng).save(os.path.join(scan, 'dark_{:03d}.jpg'.format(led)), quality=95)
        for led in range(li.NUM_LEDS):
            spot = None if led in HIDDEN else true_position(led)
            if led == REFLECTION:
                spot = (20, 20)
            photo(spot, rng).save(os.path.join(scan, 'led_{:03d}.jpg'.format(led)), quality=95)
        cls.map_path = os.path.join(scan, 'map.py')
        args = argparse.Namespace(scan=scan, hidden='guess', map=cls.map_path)
        with contextlib.redirect_stdout(io.StringIO()):
            map_leds.build(args)
        cls.map = load_module(cls.map_path)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_seen_leds_are_where_they_hang(self):
        for led in set(range(li.NUM_LEDS)) - HIDDEN - {REFLECTION}:
            with self.subTest(led=led):
                x, y = self.map.index_coord_map[led]
                tx, ty = true_position(led)
                self.assertLessEqual(numpy.hypot(x - tx, y - ty), 1.5)

    def test_hidden_and_reflected_leds_are_listed_and_guessed(self):
        self.assertEqual(set(self.map.hidden_leds), HIDDEN | {REFLECTION})
        self.assertEqual(len(self.map.index_coord_map), li.NUM_LEDS)
        # Between its neighbours, not where the reflection was.
        x, y = self.map.index_coord_map[REFLECTION]
        self.assertLess(numpy.hypot(x - true_position(REFLECTION)[0], y - true_position(REFLECTION)[1]), 5)
        # Ends of the strip take the nearest seen LED's spot.
        self.assertEqual(self.map.index_coord_map[0], self.map.index_coord_map[2])
        self.assertEqual(self.map.index_coord_map[li.NUM_LEDS - 1], self.map.index_coord_map[li.NUM_LEDS - 2])

    def test_dark_leaves_hidden_leds_out(self):
        path = os.path.join(self.tmp.name, 'map_dark.py')
        args = argparse.Namespace(scan=self.scan, hidden='dark', map=path)
        with contextlib.redirect_stdout(io.StringIO()):
            map_leds.build(args)
        dark = load_module(path)
        self.assertEqual(set(dark.index_coord_map), set(range(li.NUM_LEDS)) - HIDDEN - {REFLECTION})
        self.assertEqual(len(dark.coord_index_map), len(set(dark.index_coord_map.values())))

    def test_image_mode_uses_the_new_map(self):
        old = sys.modules.get('map')
        sys.modules['map'] = self.map
        try:
            frame = li.ImageFrames()._render(Image.new('RGB', (10, 10), (30, 60, 90)))
        finally:
            sys.modules.pop('map')
            if old is not None:
                sys.modules['map'] = old
        self.assertEqual(list(frame[:6]), [30, 60, 90] * 2)
        self.assertEqual(len(frame), li.NUM_SUBPIXELS)


    def run_web(self, job, settings=None):
        """Run a website job the way led-mapper@<job>.service does; returns status.json."""
        settings_path = os.path.join(self.tmp.name, 'map_settings.json')
        with open(settings_path, 'w') as fd:
            json.dump(settings or {}, fd)
        old = map_leds.WEB_SETTINGS
        map_leds.WEB_SETTINGS = settings_path
        try:
            with contextlib.suppress(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                map_leds.web(argparse.Namespace(job=job, state_dir=self.state))
        finally:
            map_leds.WEB_SETTINGS = old
        with open(os.path.join(self.state, 'status.json')) as fd:
            return json.load(fd)

    def test_web_build_and_apply(self):
        latest = os.path.join(self.state, 'latest')
        with contextlib.suppress(FileNotFoundError):
            os.remove(latest)
        status = self.run_web('build')
        self.assertEqual(status['state'], 'failed')
        self.assertIn('no scan yet', status['message'])

        os.symlink(os.path.relpath(self.scan, self.state), latest)
        status = self.run_web('build', {'hidden': 'dark'})
        self.assertEqual(status['state'], 'done', status['message'])
        self.assertEqual(status['result']['found'], li.NUM_LEDS - len(HIDDEN) - 1)
        self.assertEqual(status['result']['reflections'], str(REFLECTION))
        self.assertTrue(os.path.exists(os.path.join(self.scan, 'map_preview.jpg')))
        with open(os.path.join(self.scan, 'summary.json')) as fd:
            self.assertEqual(json.load(fd)['hidden'], 'dark')

        repo = os.path.join(self.tmp.name, 'repo')
        os.makedirs(repo, exist_ok=True)
        with open(os.path.join(repo, 'map.py'), 'w') as fd:
            fd.write('index_coord_map = {0: (1, 2)}\n')
        count = map_leds.apply_map(self.scan, repo)
        self.assertEqual(count, status['result']['found'])
        self.assertEqual(load_module(os.path.join(repo, 'map.py.old')).index_coord_map, {0: (1, 2)})
        self.assertEqual(len(load_module(os.path.join(repo, 'map.py')).index_coord_map), count)


class WebSettingsTest(unittest.TestCase):

    def settings(self, data):
        with tempfile.NamedTemporaryFile('w', suffix='.json') as fd:
            fd.write(data if isinstance(data, str) else json.dumps(data))
            fd.flush()
            return map_leds.web_settings(fd.name)

    def test_good_values_are_used(self):
        self.assertEqual(self.settings({'level': 60, 'exposure': 150, 'hidden': 'dark'}),
                         {'level': 60, 'exposure': 150.0, 'hidden': 'dark'})

    def test_bad_values_keep_the_defaults(self):
        defaults = {'level': map_leds.LIT_LEVEL, 'exposure': None, 'hidden': 'guess'}
        for data in ({'level': 255, 'exposure': -1, 'hidden': 'x'}, {'level': '60', 'exposure': True},
                     {'level': 2.5}, [], {}):
            with self.subTest(data=data):
                self.assertEqual(self.settings(data), defaults)
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.settings('not json'), defaults)
        self.assertEqual(map_leds.web_settings('/nonexistent/map_settings.json'), defaults)

    def test_prune_keeps_the_newest(self):
        with tempfile.TemporaryDirectory() as scans:
            for name in ('2026-12-01_1', '2026-12-02_1', '2026-12-03_1', '2026-12-04_1'):
                os.mkdir(os.path.join(scans, name))
            map_leds.prune_scans(scans, keep=2)
            self.assertEqual(sorted(os.listdir(scans)), ['2026-12-03_1', '2026-12-04_1'])


class HelpersTest(unittest.TestCase):

    def test_parse_leds(self):
        self.assertEqual(map_leds.parse_leds('3,10-12'), [3, 10, 11, 12])
        with self.assertRaises(argparse.ArgumentTypeError):
            map_leds.parse_leds('0-{}'.format(li.NUM_LEDS))

    def test_ranges(self):
        self.assertEqual(map_leds.ranges([1, 2, 3, 7, 9, 10]), '1-3, 7, 9-10')


if __name__ == '__main__':
    unittest.main()
