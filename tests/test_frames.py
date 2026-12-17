"""Frames sent to the Arduino, image mode, and the audio maths."""

import glob
import os
import unittest
from unittest import mock

import numpy

from support import REPO
import led_interface as li

FRAME_LENGTH = li.NUM_SUBPIXELS


class ColourTest(unittest.TestCase):

    def test_to_byte_range_and_rounding(self):
        # 0.5 gives 127, not 128, exactly like the colour library the old code used.
        self.assertEqual([li.to_byte(v) for v in (0, 0.5, 0.6, 1, -1, 2)], [0, 127, 153, 255, 0, 255])

    @unittest.skipUnless(__import__('importlib').util.find_spec('colour'), 'colour library not installed')
    def test_to_byte_matches_old_colour_library(self):
        from colour import Color
        rng = numpy.random.default_rng(0)
        for _ in range(2000):
            rgb = tuple(float(v) for v in rng.random(3))
            old_hex = Color(rgb=rgb).hex_l[1:]
            old = [int(old_hex[i:i + 2], 16) for i in (0, 2, 4)]
            self.assertEqual([li.to_byte(v) for v in rgb], old, rgb)


class PatternFrameTest(unittest.TestCase):

    def setUp(self):
        # Static mode: music mode always twinkles, and these check exact colours.
        self.config = dict(li.DEFAULT_CONFIG, mode='static')

    def test_every_pattern_and_option_gives_a_full_frame(self):
        builder = li.FrameBuilder(numpy.random.default_rng(0))
        for pattern in range(len(li.PATTERNS)):
            for shimmer in (False, True):
                for runners in (False, True):
                    config = dict(self.config, shimmer=shimmer, use_runners=runners)
                    colors = li.pattern_colors(pattern, li.DEFAULT_CUSTOM_COLORS)
                    data = builder.build(colors, 0.7, config)
                    self.assertEqual(len(data), FRAME_LENGTH)
                    self.assertLessEqual(max(data), li.MAX_COLOR)

    def test_any_number_of_colours_fills_the_strip(self):
        builder = li.FrameBuilder()
        for count in range(1, 12):
            self.assertEqual(len(builder.build([(1, 0, 0)] * count, 1, self.config)), FRAME_LENGTH)

    def test_shimmer_is_always_on_in_music_mode(self):
        def twinkles(**settings):
            config = dict(self.config, use_runners=False, **settings)
            return len(set(li.FrameBuilder(numpy.random.default_rng(1)).build([(0.5, 0.5, 0.5)], 1, config))) > 1
        self.assertTrue(twinkles(mode='music', shimmer=False))
        self.assertTrue(twinkles(mode='static', shimmer=True))
        self.assertFalse(twinkles(mode='static', shimmer=False))
        self.assertFalse(twinkles(mode='pulse', shimmer=False))

    def test_runners_stay_off_pictures(self):
        config = dict(self.config, use_runners=True, num_runners=3, runner_length=4, mode='static', shimmer=False)
        picture = [numpy.zeros(li.NUM_SUBPIXELS)]
        self.assertEqual(max(li.FrameBuilder().build([(0, 0, 0)], 1, config, picture)), 0)
        self.assertGreater(max(li.FrameBuilder().build([(0, 0, 0)], 1, config)), 0)   # but over patterns

    def test_two_colour_pattern_alternates(self):
        data = li.FrameBuilder().build([(1, 0, 0), (0, 1, 0)], 1, self.config)
        # Full brightness is 254: 255 marks the start of a message to the Arduino.
        self.assertEqual(data[0:6], bytes([254, 0, 0, 0, 254, 0]))
        self.assertEqual(data[-6:], bytes([254, 0, 0, 0, 254, 0]))

    def test_runners_wrap_and_move(self):
        config = dict(self.config, use_runners=True, num_runners=2, runner_length=3,
                      runner_distance=100, runner_speed=1)
        builder = li.FrameBuilder()
        last = li.NUM_LEDS - 1
        builder.position = last - 1
        data = builder.build([(0, 0, 0)], 0.5, config)
        lit = [i for i in range(li.NUM_LEDS) if data[3 * i]]
        self.assertEqual(lit, [0, 98, 99, 100, last - 1, last])     # the first runner wraps round
        self.assertEqual(data[3 * (last - 1)], min(li.MAX_COLOR, 2 * int(255 * 0.5)))
        self.assertEqual(builder.position, last)

    def test_pulse_is_a_triangle_wave(self):
        values = [round(li.pulse_brightness(p, 10), 2) for p in range(11)]
        self.assertEqual(values, [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.4, 0.3, 0.2, 0.1, 0.0])


class ImageTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.old_cwd = os.getcwd()
        os.chdir(REPO)
        cls.images = li.ImageFrames()

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.old_cwd)

    def test_every_image_gives_full_frames(self):
        config = dict(li.DEFAULT_CONFIG, load_image=True, num_runners=10)
        for path in sorted(p for p in glob.glob('images/*') if os.path.isfile(p)):   # not images/thumbs/
            with self.subTest(path=path):
                frames = self.images.load(path)
                self.assertTrue(frames)
                self.assertTrue(all(len(f) == li.NUM_SUBPIXELS for f in frames))
                for runners in (False, True):
                    data = li.FrameBuilder().build([(1, 1, 1)], 0.8, dict(config, use_runners=runners), frames)
                    self.assertEqual(len(data), FRAME_LENGTH)

    def test_mapping_matches_the_old_pixel_by_pixel_code(self):
        from map import index_coord_map
        from PIL import Image
        xs = [c[0] for c in index_coord_map.values()]
        ys = [c[1] for c in index_coord_map.values()]
        min_x, min_y, max_x, max_y = min(xs), min(ys), max(xs), max(ys)
        for path in ('images/rainbowvert.png', 'images/smile.jpg', 'images/redblue.png'):
            with self.subTest(path=path):
                image = Image.open(path).convert('RGB')
                width, height = image.size
                expected = [0] * li.NUM_SUBPIXELS
                for index, (x, y) in index_coord_map.items():
                    px = int((float(x - min_x) / float(max_x - min_x)) * float(width - 1))
                    py = int((float(y - min_y) / float(max_y - min_y)) * float(height - 1))
                    expected[index * 3:index * 3 + 3] = image.getpixel((px, py))
                self.assertEqual(list(li.ImageFrames().load(path)[0]), expected)

    def test_broken_path_is_remembered(self):
        images = li.ImageFrames()
        with self.assertLogs('led_strips', 'ERROR') as logs:
            self.assertIsNone(images.get('images/does_not_exist.gif'))
            self.assertIsNone(images.get('images/does_not_exist.gif'))
        self.assertEqual(len(logs.records), 1)

    def test_gif_loads_all_frames(self):
        frames = li.ImageFrames().get('images/rainbow.gif')
        self.assertGreater(len(frames), 1)

    def test_gif_frame_is_held_for_gif_delay_frames(self):
        builder = li.FrameBuilder()
        config = dict(li.DEFAULT_CONFIG, load_image=True, gif_delay=3, mode='static', amplitude=1.0)
        frames = [numpy.full(li.NUM_SUBPIXELS, value) for value in (10, 20)]
        shown = [builder.build([], 1, config, frames)[1] for _ in range(7)]
        self.assertEqual(shown, [10, 10, 10, 20, 20, 20, 10])


RATE = 32000


def kick(n):
    """A synthetic kick drum: a falling ~110 to 50 Hz thump that dies away."""
    t = numpy.arange(n) / RATE
    freq = 50 + 60 * numpy.exp(-t / 0.03)
    return 0.6 * numpy.sin(2 * numpy.pi * numpy.cumsum(freq) / RATE) * numpy.exp(-t / 0.12)


def music(seconds, kicks_at=(), bass=0.15, hiss=0.003, seed=0):
    """A steady 73 Hz bass line, a 440 Hz note, hiss, and kicks at the given times."""
    n = int(seconds * RATE)
    t = numpy.arange(n) / RATE
    x = (bass * numpy.sin(2 * numpy.pi * 73 * t) + 0.05 * numpy.sin(2 * numpy.pi * 440 * t)
         + numpy.random.default_rng(seed).normal(0, hiss, n))
    for at in kicks_at:
        i = int(at * RATE)
        m = min(int(0.4 * RATE), n - i)
        x[i:i + m] += kick(m)
    return x


def run_analyzer(signal, config, chunk=RATE // 33):
    """Feed the analyser like the main loop does; return (brightness per frame, analyser)."""
    analyzer = li.BassAnalyzer(RATE)
    shown = [li.shape_brightness(analyzer.process(signal[i:i + chunk], config), config)
             for i in range(0, len(signal) - chunk + 1, chunk)]
    return numpy.array(shown), analyzer


class BassAnalyzerTest(unittest.TestCase):

    def setUp(self):
        self.old_err = numpy.seterr(all='raise')   # as in led_interface.main()
        self.config = dict(li.DEFAULT_CONFIG, mode='music')

    def tearDown(self):
        numpy.seterr(**self.old_err)

    def test_silence_is_dark_and_raises_nothing(self):
        shown, analyzer = run_analyzer(numpy.zeros(3 * RATE), self.config)
        self.assertEqual(set(shown), {0.0})
        self.assertEqual(analyzer.kicks, 0)

    def test_no_new_audio_is_fine(self):
        analyzer = li.BassAnalyzer(RATE)
        analyzer.process(music(1, kicks_at=[0.5]), self.config)
        before = analyzer.flash
        value = analyzer.process(numpy.zeros(0), self.config)
        self.assertEqual(analyzer.flash, before)
        self.assertTrue(0 <= value <= 1)

    def test_every_kick_is_found_and_flashes_full(self):
        kicks = numpy.arange(1.0, 6.0, 0.5)
        shown, analyzer = run_analyzer(music(6, kicks), self.config)
        # One onset when the bass line starts, then one per kick.
        self.assertEqual(analyzer.kicks, 1 + len(kicks))
        for at in kicks:
            frame = int(at * 33)
            with self.subTest(kick_at=at):
                self.assertEqual(max(shown[frame:frame + 3]), 1.0)

    def small_kicks(self, other=0.0):
        """Kicks at 1.0-3.0 s, the ones at 2.0 and 3.0 s at 40% of the size, over a quiet bass
        line; `other` adds that much non-bass sound (a 440 Hz and a 660 Hz note)."""
        signal = music(5, [1.0, 1.5, 2.0, 2.5, 3.0], bass=0.05)
        for at in (2.0, 3.0):
            i = int(at * RATE)
            m = int(0.4 * RATE)
            signal[i:i + m] -= 0.6 * kick(m)
        t = numpy.arange(len(signal)) / RATE
        return signal + other * (numpy.sin(2 * numpy.pi * 440 * t) + numpy.sin(2 * numpy.pi * 660 * t))

    @staticmethod
    def peak(shown, at):
        return max(shown[int(at * 33):int(at * 33) + 3])

    def test_bass_driven_music_flashes_every_kick(self):
        shown, analyzer = run_analyzer(self.small_kicks(), self.config)
        self.assertEqual(analyzer.kicks, 6)
        self.assertGreater(analyzer.bass_drive, 0.99)
        for at in (1.5, 2.0, 2.5, 3.0):
            self.assertEqual(self.peak(shown, at), 1.0)

    def test_kicks_under_other_music_flash_dimly(self):
        shown, analyzer = run_analyzer(self.small_kicks(other=0.5), self.config)
        self.assertEqual(analyzer.kicks, 6)
        self.assertLess(analyzer.bass_drive, 0.01)
        glow = self.config['level_weight'] ** self.config['gamma']    # the bass level's most
        for at in (1.5, 2.0, 2.5, 3.0):
            # No flash above the bass glow (the flash is capped at QUIET_FLASH)
            self.assertLessEqual(self.peak(shown, at), max(glow, li.QUIET_FLASH ** 2) + 1e-9)

    def test_small_kicks_flash_less_when_the_bass_share_is_middling(self):
        # Middling bass share: the bass doesn't lift or cap the flash; kick_scaling decides
        with mock.patch.object(li, 'BASS_SHARE_HIGH', 100.0), mock.patch.object(li, 'QUIET_FLASH', 1.0):
            shown, _ = run_analyzer(self.small_kicks(), self.config)
            for at in (1.5, 2.5):
                self.assertEqual(self.peak(shown, at), 1.0)
            for at in (2.0, 3.0):
                self.assertLess(self.peak(shown, at), 0.3)
            shown, _ = run_analyzer(self.small_kicks(), dict(self.config, kick_scaling=0))
            self.assertEqual(self.peak(shown, 2.0), 1.0)

    def test_fast_and_double_kicks_over_loud_bass(self):
        for name, kicks in [('every 250 ms', numpy.arange(1.0, 5.0, 0.25)),
                            ('pairs 150 ms apart', [t for b in numpy.arange(1.0, 5.0, 0.5) for t in (b, b + 0.15)])]:
            with self.subTest(name):
                _, analyzer = run_analyzer(music(5, kicks, bass=0.3), self.config)
                self.assertEqual(analyzer.kicks, 1 + len(kicks))

    def test_dark_between_kicks(self):
        shown, _ = run_analyzer(music(6, numpy.arange(1.0, 6.0, 0.5)), self.config)
        # Just before each kick (after the flash has faded) the bass line alone is dim.
        before_kicks = [shown[int(at * 33) - 2] for at in numpy.arange(1.5, 6.0, 0.5)]
        self.assertLess(max(before_kicks), 0.15)

    def test_held_bass_note_is_steady(self):
        shown, analyzer = run_analyzer(music(4), self.config)
        settled = shown[33:]
        self.assertLess(settled.max() - settled.min(), 0.1)
        self.assertGreater(settled.min(), 0.1)          # but visible
        self.assertLessEqual(analyzer.kicks, 1)         # only the note starting

    def test_noise_floor_silences_hiss(self):
        hiss = music(3, bass=0, seed=1)
        _, analyzer = run_analyzer(hiss, self.config)
        self.assertGreater(analyzer.kicks, 0)           # without a floor, hiss looks like music
        shown, analyzer = run_analyzer(hiss, dict(self.config, noise_floor=0.002))
        self.assertEqual(analyzer.kicks, 0)
        self.assertEqual(shown.max(), 0.0)
        # ...and the floor doesn't hide real kicks
        _, analyzer = run_analyzer(music(3, [1.0, 1.5, 2.0]), dict(self.config, noise_floor=0.002))
        self.assertEqual(analyzer.kicks, 4)

    def test_chunk_size_does_not_matter(self):
        signal = music(4, numpy.arange(1.0, 4.0, 0.5))
        counts = {run_analyzer(signal, self.config, chunk)[1].kicks for chunk in (100, 512, 970, 4000)}
        self.assertEqual(len(counts), 1)

    def test_loud_noise_stays_between_0_and_1(self):
        rng = numpy.random.default_rng(3)
        shown, _ = run_analyzer(rng.normal(0, 0.5, 3 * RATE) * numpy.repeat(rng.random(30), RATE // 10),
                                self.config)
        self.assertGreaterEqual(shown.min(), 0)
        self.assertLessEqual(shown.max(), 1)

    def test_silence_goes_back_to_pattern_brightness(self):
        config = dict(self.config, amplitude=0.7)
        quiet = numpy.random.default_rng(2).normal(0, 0.00005, 6 * RATE)     # the line-in's hiss
        signal = numpy.concatenate([music(2, [0.5, 1.0, 1.5]), quiet, music(1, [0.2])])
        chunk = RATE // 20
        analyzer = li.BassAnalyzer(RATE)
        shown = []
        for i in range(0, len(signal) - chunk + 1, chunk):
            level = analyzer.process(signal[i:i + chunk], config)
            shown.append(li.music_brightness(level, analyzer, config))
        at = lambda seconds: shown[int(seconds * 20)]
        # Silence from 2 s: dark until silence_s (3 s) has passed, then a 1 s fade
        self.assertLess(at(4.5), 0.1)
        self.assertAlmostEqual(at(5.5), 0.7 * 0.5 + at(4.5) * 0.5, delta=0.05)
        self.assertAlmostEqual(at(7.5), 0.7)             # pattern-mode brightness
        # Music again from 8 s: straight back to following it (a kick at 8.2 s)
        self.assertEqual(analyzer.silent_s, 0.0)
        self.assertLess(at(8.15), 0.5)                  # the bass line's start flashed; now dips
        self.assertGreater(max(shown[int(8.2 * 20):int(8.4 * 20)]), 0.9)

        # 0 turns it off
        analyzer = li.BassAnalyzer(RATE)
        for i in range(0, 8 * RATE, chunk):
            level = analyzer.process(signal[i:i + chunk], config)
        self.assertLess(li.music_brightness(level, analyzer, dict(config, silence_s=0)), 0.1)

    def test_quiet_music_without_bass_is_not_silence(self):
        t = numpy.arange(6 * RATE) / RATE
        piano = 0.002 * numpy.sin(2 * numpy.pi * 440 * t)       # quiet, and nothing in the bass band
        _, analyzer = run_analyzer(piano, self.config)
        self.assertEqual(analyzer.silent_s, 0.0)

    def test_shape_brightness(self):
        config = dict(self.config, gamma=2.0, min_brightness=0.1)
        self.assertEqual(li.shape_brightness(0, config), 0.1)
        self.assertEqual(li.shape_brightness(1, config), 1.0)
        self.assertAlmostEqual(li.shape_brightness(0.5, config), 0.1 + 0.9 * 0.25)
        self.assertEqual(li.shape_brightness(5, config), 1.0)


if __name__ == '__main__':
    unittest.main()
