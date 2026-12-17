#!/usr/bin/env python3
"""Music-reactive Christmas lights for the Raspberry Pi.

Listens to the Audio Injector sound card, turns the loudness of the bass into a
brightness value and streams colour frames over USB serial to the Arduino Mega
running FastLED (arduino_code/led_control.ino). The colours can also be
mirrored to Pixelblaze controllers over websocket.

Files this script uses, relative to the working directory (/opt/led_strips):
  config.json        settings, re-read every frame so the website can change them live
  colorsettings.txt  first two lines are the two custom colours ("r,g,b" from 0 to 1)
  network.cfg        Pixelblaze addresses (not in git)
  status.log         rewritten every second with our PID and the time, so the
                     website can tell we are alive
  images/, map.py    pictures for image mode, and where each LED is on the tree
"""

import collections
import configparser
import json
import logging
import math
import os
import signal
import sys
import threading
import time

import numpy
import serial
from PIL import Image
from scipy.signal import butter, lfilter, sosfilt, sosfilt_zi
from websocket import create_connection

logger = logging.getLogger('led_strips')

# Arduino. NUM_LEDS must match NUM_LEDS in arduino_code/led_control.ino.
SERIAL_PORT = '/dev/ttyACM0'
# Faster doesn't help: the Mega's USB chip delivers only ~52 kB/s at any baud rate
# (1,000,000 was tried in Dec 2026), so a frame takes ~29 ms to arrive + ~20 ms to draw.
SERIAL_BAUD = 500000
NUM_LEDS = 348                    # 0-347: the strip on the tree ends at 347 (mapped Dec 2026)
NUM_SUBPIXELS = NUM_LEDS * 3      # one byte each for red, green and blue
FRAME_COMMAND = 0                 # command byte meaning "one colour per LED follows"
MAX_COLOR = 254                   # 255 (START_BYTE) is reserved for marking where a message starts
SERIAL_WRITE_TIMEOUT = 1.0        # seconds; longer means the Arduino stopped reading
# The Arduino loses any byte that arrives while FastLED.show() runs (about 15 ms
# for 500 LEDs, less for 348, with interrupts off), so we must never send while it's drawing.
#
# Protocol 2 (arduino_code/led_control.ino since Nov 2026): every message starts
# with START_BYTE, and the Arduino answers ACK_BYTE once it has shown it. We wait
# for that answer before sending the next frame. If a byte is lost anyway, the
# Arduino drops that frame and the next START_BYTE puts it back in step.
START_BYTE = 0xFF
ACK_BYTE = b'K'
ACK_TIMEOUT = 0.25                # seconds; a frame takes ~30 ms to send + ~15 ms to show
MISSED_ACK_REPORT = 60            # seconds between warnings about frames without an answer
PROTOCOL_2_GREETING = 'protocol 2'

# Protocol 1 (the firmware before Nov 2026; used if the Arduino doesn't say
# "protocol 2" at startup): no start marker and no answer. The Arduino only finds
# the start of a frame by counting bytes, so after each frame wait SHOW_GAP and
# hope it has finished drawing. One lost byte shifts every frame after it until
# the next resync, which is why protocol 2 replaced it.
FRAME_LENGTH = NUM_SUBPIXELS + 1
SHOW_GAP = 0.020
# A burst of FRAME_LENGTH palette commands (0x02, each one byte long) brings the
# Arduino back to the start of a frame wherever it was. The strip briefly shows
# its built-in Christmas palette. Each palette command is a full redraw
# (~3 ms to fill + 15 ms to show), and while it fills, the Arduino queues up
# to ~63 more commands from the burst, so it keeps redrawing for over a second
# after the burst ends. RESYNC_SETTLE must outlast that backlog: if the first
# frame arrives during a redraw, its first bytes are lost and every frame after
# it is counted from the wrong byte (shifted colours, and flicker whenever a
# dim colour value of 1 or 2 lands where a command byte is expected).
# 0.1 s was too short (seen on the strips, Nov 2026); 2 s tested clean.
RESYNC_BYTE = 0x02
RESYNC_SETTLE = 2.0

# Audio input (Audio Injector HAT), passed straight through to the speakers.
AUDIO_CHANNELS = 2
AUDIO_RATE = 32000
AUDIO_BUFFER_FRAMES = 512         # 16 ms per buffer: less delay between the music and the lights
AUDIO_QUEUE_BUFFERS = 64          # keep at most ~1 s of audio waiting to be analysed
AUDIO_PROBLEM_REPORT = 60         # seconds between warnings about audio overruns/underruns
# Bass analysis (BassAnalyzer)
SILENCE_FADE_S = 1.0              # seconds to fade from the music to pattern-mode brightness
KICK_BAND_HZ = (40, 120)          # the kick drum's thump; bass guitar and voices sit mostly above
HOP = 256                         # samples between envelope readings (8 ms)
FAST_ENVELOPE_S = 0.015           # smooths the band's power just enough to follow single hits
KICK_RISE_HOPS = 6                # a kick is a jump above the lowest reading of the last ~50 ms...
KICK_AVERAGE_S = 0.5              # ...to above the average over about this long
KICK_MIN_GAP_S = 0.1              # at most one kick per 100 ms
KICK_ATTACK_S = 0.05              # a kick's loudest moment comes within this long of finding it
KICK_FULL_AT = 0.8                # a kick this close to the loudest recent bass flashes fully
BASS_SHARE_S = 1.0                # the bass's share of the whole sound, averaged over about this long:
BASS_SHARE_LOW = 0.15             # ...at or below this, kicks only flash dimly (bass isn't driving it)
BASS_SHARE_HIGH = 0.5             # ...at or above this, every kick flashes fully (bass-driven music)
QUIET_FLASH = 0.3                 # the most a kick flashes when the bass share is low
STREAM_TIMEOUT = 0.25             # seconds without audio before a frame counts as a stall
MAX_STALLS = 2                    # restart the audio stream after more stalls than this

CONFIG_FILE = 'config.json'
COLOR_FILE = 'colorsettings.txt'
STATUS_FILE = 'status.log'
NETWORK_FILE = 'network.cfg'
PIXELBLAZE_SECTIONS = ['pixelblaze', 'pixelblaze_cabinets']
PIXELBLAZE_TIMEOUT = 2            # seconds allowed for connecting or sending
PIXELBLAZE_RETRY_INTERVAL = 30    # seconds between reconnect attempts

# Used for any setting that is missing from config.json or can't be read.
DEFAULT_CONFIG = {
    'mode': 'music',              # static, pulse or music
    'global_brightness': 1.0,     # multiplies every brightness
    'amplitude': 1.0,             # brightness in static mode, 0.0 to 1.0
    'pulsewidth': 50,             # frames per pulse in pulse mode
    'decay_len': 40,              # frames of history used to judge how loud "loud" is
    # Music mode (see BassAnalyzer):
    'release_s': 0.2,             # seconds for the bass level to fade after a hit
    'kick_sensitivity': 1.6,      # a kick is the bass jumping to this many times its recent average
    'kick_decay_s': 0.15,         # seconds for a kick's flash to fade
    'kick_scaling': 1.0,          # 1: a kick flashes as bright as it is big next to the recent loudest
                                  # bass; 0: every kick is a full flash
    'level_weight': 0.6,          # brightness from the bass level between kicks
    'gamma': 2.0,                 # >1 darkens the in-between, so beats stand out (2 is about right for eyes)
    'min_brightness': 0.0,        # never go darker than this in music mode
    'noise_floor': 0.00005,       # bass below this (kick-band RMS) counts as silence. The line-in's
                                  # hiss measured ~0.00002 (Dec 2026); see tools/bass_meter.py --noise
    'silence_level': 0.0002,      # the whole line-in (RMS) below this is silence, not quiet music
    'silence_s': 3.0,             # after this long silent, music mode shows the patterns at
                                  # `amplitude` like pattern mode, until sound comes back. 0 = never
    'adjust': 1.0,                # passed to the Pixelblazes
    'pattern_time': 10,           # seconds between colour patterns
    'wireless_music': False,      # True: Pixelblazes pulse with the music too
    'shimmer': False,             # add random flicker (always on in music mode)
    'use_runners': False,         # add bright moving dots (never over a picture)
    'num_runners': 3,
    'runner_length': 10,          # LEDs per runner
    'runner_distance': 100,       # LEDs between runners
    'runner_speed': 1,            # LEDs per frame
    'load_image': False,          # show an image instead of the colour patterns
    'image_path': './images/rainbow.gif',
    'gif_delay': 2,               # frames to hold each GIF frame
    'sleep_time': 0.04,           # not used; kept so the website can still set it
}
INT_SETTINGS = {'pulsewidth', 'decay_len', 'num_runners', 'runner_length',
                'runner_distance', 'runner_speed', 'gif_delay'}
MIN_VALUES = {'pulsewidth': 1, 'decay_len': 1, 'gif_delay': 1, 'num_runners': 0, 'runner_length': 0,
              'release_s': 0.01, 'kick_sensitivity': 1.0, 'kick_decay_s': 0.01, 'kick_scaling': 0.0,
              'level_weight': 0.0,
              'gamma': 0.1, 'min_brightness': 0.0, 'noise_floor': 0.0, 'silence_level': 0.0,
              'silence_s': 0.0}
MAX_VALUES = {'kick_scaling': 1.0, 'level_weight': 1.0, 'min_brightness': 1.0}
MODES = ('static', 'pulse', 'music')

DEFAULT_CUSTOM_COLORS = ((1.0, 1.0, 1.0), (0.5, 0.5, 0.0))

# The colour patterns the lights cycle through. None means the two custom
# colours from colorsettings.txt.
PATTERNS = [
    [(1, 0, 0), (1, 0, 0), (0, 1, 0), (0, 1, 0)],               # red, red, green, green
    [(1, 0, 0), (0, 1, 0), (0, 0, 1)],                          # red, green, blue
    [(1, 0, 0), (0, 1, 0), (1, 0.8, 0), (0, 0, 1), (1, 0, 1)],  # five colours
    [(0, 1, 1), (0, 0, 1)],                                     # blues
    [(0.9, 0.8, 0.8), (0.5, 0.45, 0.45)],                       # warm white
    [(0, 1, 0), (0, 1, 0)],                                     # green
    None,                                                       # custom colours
]
FIRST_PATTERN = 1


# ---------------------------------------------------------------- settings

def _convert_setting(key, value, default):
    """Convert a value from config.json to the type of its default, or raise ValueError."""
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in ('true', 'false'):
            return value.strip().lower() == 'true'
        raise ValueError('expected true or false')
    if isinstance(default, (int, float)):
        if isinstance(value, bool):
            raise ValueError('expected a number')
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('expected a finite number')
        if key in INT_SETTINGS:
            number = int(round(number))
        number = max(number, MIN_VALUES.get(key, number))
        return min(number, MAX_VALUES.get(key, number))
    if key == 'mode' and value not in MODES:
        raise ValueError('expected one of ' + ', '.join(MODES))
    return str(value)


class ConfigFile:
    """config.json, re-read on every frame.

    A setting that is missing falls back to DEFAULT_CONFIG; one that is invalid
    (for example a half-written file) keeps its previous value.
    """

    def __init__(self, path=CONFIG_FILE):
        self.path = path
        self.values = dict(DEFAULT_CONFIG)
        self._last_text = None

    def reload(self):
        try:
            with open(self.path) as fd:
                text = fd.read()
        except OSError as e:
            if self._last_text is not False:
                logger.warning("Can't read %s (%s); using previous settings", self.path, e)
                self._last_text = False
            return self.values
        if text == self._last_text:
            return self.values
        self._last_text = text

        try:
            raw = json.loads(text)
            if not isinstance(raw, dict):
                raise ValueError('top level is not an object')
        except ValueError as e:
            logger.warning('%s is not valid (%s); using previous settings', self.path, e)
            return self.values

        values = {}
        for key, default in DEFAULT_CONFIG.items():
            if key not in raw:
                values[key] = default
                continue
            try:
                values[key] = _convert_setting(key, raw[key], default)
            except (TypeError, ValueError) as e:
                logger.warning('Ignoring %s=%r in %s (%s)', key, raw[key], self.path, e)
                values[key] = self.values[key]
        self.values = values
        return values


def read_custom_colors(path=COLOR_FILE):
    """Return the two custom colours from the first two lines of colorsettings.txt."""
    try:
        with open(path) as fd:
            lines = fd.readlines()
        colors = tuple(tuple(float(v) for v in line.strip().split(',')) for line in lines[:2])
        if len(colors) != 2 or any(len(c) != 3 for c in colors):
            raise ValueError
        return colors
    except (OSError, ValueError):
        return DEFAULT_CUSTOM_COLORS


def pattern_colors(index, custom_colors):
    """Full-brightness colours for pattern number `index`."""
    pattern = PATTERNS[index]
    return list(custom_colors) if pattern is None else list(pattern)


def to_byte(value):
    """Turn a colour value from 0.0 to 1.0 into a byte, rounding like the colour library."""
    return max(0, min(255, int(value * 255 + 0.5 - 5e-7)))


# ------------------------------------------------------------------- audio

class AudioInput:
    """The sound card stream. Audio is passed straight through to the output.

    Every buffer is queued for take(), so the analysis sees all of the audio,
    not just whichever buffer happens to be the latest when a frame is drawn.
    """

    def __init__(self):
        import pyaudio  # imported here so the rest of the module works without it
        self._pyaudio = pyaudio
        self._pa = pyaudio.PyAudio()
        self.stream = None
        self._chunks = collections.deque(maxlen=AUDIO_QUEUE_BUFFERS)
        self.got_audio = False
        self.last_callback = 0.0
        self.problems = 0      # buffers PortAudio flagged (input overflow, output underflow)

    def _callback(self, in_data, frame_count, time_info, status):
        self.last_callback = time.time()
        if status:
            self.problems += 1
        self._chunks.append(in_data)
        self.got_audio = True
        return (in_data, self._pyaudio.paContinue)

    def take(self):
        """All audio since the last call, mixed to mono (float64). Empty if there's none."""
        chunks = []
        while True:
            try:
                chunks.append(self._chunks.popleft())
            except IndexError:
                break
        samples = numpy.frombuffer(b''.join(chunks), dtype=numpy.float32)
        return samples.reshape(-1, AUDIO_CHANNELS).mean(axis=1, dtype=numpy.float64)

    def open(self):
        self._chunks.clear()
        self.got_audio = False
        self.stream = self._pa.open(format=self._pyaudio.paFloat32,
                                    channels=AUDIO_CHANNELS,
                                    rate=AUDIO_RATE,
                                    input=True,
                                    output=True,
                                    frames_per_buffer=AUDIO_BUFFER_FRAMES,
                                    stream_callback=self._callback)
        self.stream.start_stream()

    def is_active(self):
        return self.stream is not None and self.stream.is_active()

    def close(self):
        if self.stream is not None:
            self.stream.stop_stream()
            self.stream.close()
            self.stream = None

    def terminate(self):
        self.close()
        self._pa.terminate()


class BassAnalyzer:
    """Turns line-in audio into a brightness from 0.0 to 1.0, with the kick drum emphasised.

    1. Keep only the kick drum's band (KICK_BAND_HZ) of the mono mix. The filter
       runs continuously across buffers, so a steady bass note reads steady.
    2. Follow that band's loudness (RMS) with a fast envelope, read every HOP samples.
    3. Level: jumps up at once with the bass, fades over `release_s`, and is
       scaled against the loudest of the last `decay_len` frames.
    4. Kick: the envelope jumps to `kick_sensitivity` x its lowest reading of the
       last ~50 ms (a sharp attack), and above its average over ~KICK_AVERAGE_S
       (not just a small blip). Each kick is a full-brightness flash that fades
       over `kick_decay_s`.
    5. brightness = the larger of the flash and `level_weight` x level. The flash is
       the strongest it was during the frame, so a kick that lands just before a
       frame is drawn still shows at full brightness.

    shape_brightness() then applies `gamma` and `min_brightness`.
    """

    def __init__(self, rate=AUDIO_RATE):
        self.rate = rate
        self._sos = butter(4, KICK_BAND_HZ, btype='bandpass', fs=rate, output='sos')
        self._band_state = sosfilt_zi(self._sos) * 0.0
        smoothing = math.exp(-1.0 / (FAST_ENVELOPE_S * rate))
        self._env_b, self._env_a = [1.0 - smoothing], [1.0, -smoothing]
        self._env_state = numpy.zeros(1)
        self._hop_dt = HOP / rate
        self._average_keep = math.exp(-self._hop_dt / KICK_AVERAGE_S)
        self._since_hop = 0                 # samples since the last envelope reading
        self._recent = collections.deque(maxlen=KICK_RISE_HOPS)
        self._since_kick = float('inf')
        self._attack_left = 0.0             # seconds left to measure the current kick's peak
        self.history = collections.deque([0.0], maxlen=40)
        # Read by tools/bass_meter.py and the tests:
        self.envelope = 0.0                 # kick-band RMS at the last reading
        self.average = 0.0                  # its recent average
        self.level_envelope = 0.0           # envelope with the slow release
        self.level = 0.0                    # level_envelope scaled to 0..1
        self.flash = 0.0
        self._frame_flash = 0.0
        self.kicks = 0                      # kicks detected so far
        self.loudness = 0.0                 # RMS of the whole line-in over the last frame
        self.silent_s = 0.0                 # how long the line-in has been below silence_level
        self._band_power = 0.0              # averaged over BASS_SHARE_S
        self._all_power = 0.0
        self.bass_share = 0.0               # kick-band RMS / whole line-in RMS
        self.bass_drive = 0.0               # bass_share mapped to 0..1 (LOW..HIGH)

    def process(self, mono, config):
        """Analyse the samples that arrived since the last frame; return this frame's brightness."""
        if self.history.maxlen != config['decay_len']:
            self.history = collections.deque(self.history, maxlen=config['decay_len'])
        self._frame_flash = self.flash
        if len(mono):
            self.loudness = math.sqrt(float(numpy.mean(mono * mono)))
            if self.loudness < config['silence_level']:
                self.silent_s += len(mono) / self.rate
            else:
                self.silent_s = 0.0
            with numpy.errstate(under='ignore'):
                band, self._band_state = sosfilt(self._sos, mono, zi=self._band_state)
                power, self._env_state = lfilter(self._env_b, self._env_a, band * band,
                                                 zi=self._env_state)
            keep = math.exp(-len(mono) / self.rate / BASS_SHARE_S)
            self._band_power = keep * self._band_power + (1 - keep) * float(numpy.mean(band * band))
            self._all_power = keep * self._all_power + (1 - keep) * self.loudness ** 2
            if self._all_power > 1e-12:
                self.bass_share = math.sqrt(self._band_power / self._all_power)
            self.bass_drive = min(1.0, max(0.0, (self.bass_share - BASS_SHARE_LOW)
                                                / (BASS_SHARE_HIGH - BASS_SHARE_LOW)))
            first = HOP - self._since_hop - 1
            self._since_hop = (self._since_hop + len(mono)) % HOP
            for i in range(first, len(power), HOP):
                self._step(math.sqrt(max(float(power[i]), 0.0)), config)

        self.history.append(self.level_envelope)
        loudest = max(self.history)
        if loudest > 1e-9 and loudest > config['noise_floor']:
            self.level = min(1.0, self.level_envelope / loudest)
        else:
            self.level = 0.0
        return max(self._frame_flash, config['level_weight'] * self.level)

    def _step(self, envelope, config):
        """One envelope reading, every HOP samples."""
        dt = self._hop_dt
        self.envelope = envelope
        self.average = self._average_keep * self.average + (1 - self._average_keep) * envelope
        self.flash *= math.exp(-dt / config['kick_decay_s'])
        self._since_kick += dt

        recent_low = min(self._recent) if self._recent else 0.0
        self._recent.append(envelope)
        if (envelope > config['kick_sensitivity'] * recent_low and envelope > self.average
                and envelope > config['noise_floor'] and self._since_kick >= KICK_MIN_GAP_S):
            self.kicks += 1
            self._since_kick = 0.0
            self._attack_left = KICK_ATTACK_S

        if self._attack_left > 0:
            # The flash is as bright as the kick is big next to the loudest bass of the last
            # `decay_len` frames (kick_scaling 1), or always full (kick_scaling 0). Kicks vary
            # a little (and add to the bass line differently), so near the loudest is full.
            loudest = KICK_FULL_AT * max(max(self.history), self.level_envelope, envelope)
            strength = min(1.0, envelope / loudest) if loudest > 0 else 1.0
            flash = 1.0 - config['kick_scaling'] * (1.0 - strength)
            # When bass drives the music every kick is full; when it's a small part of the
            # sound (a quiet intro, a ballad) kicks only flash dimly and the glow carries it.
            drive = self.bass_drive
            flash = min(max(flash, drive), QUIET_FLASH + (1.0 - QUIET_FLASH) * drive)
            self.flash = max(self.flash, flash)
            self._frame_flash = max(self._frame_flash, self.flash)
            self._attack_left -= dt

        if envelope <= config['noise_floor']:
            envelope = 0.0
        self.level_envelope = max(envelope, self.level_envelope * math.exp(-dt / config['release_s']))


def shape_brightness(value, config):
    """Music mode: apply gamma (so the in-between is darker and beats stand out) and the floor."""
    value = max(0.0, min(1.0, value))
    floor = config['min_brightness']
    return floor + (1.0 - floor) * value ** config['gamma']


def music_brightness(level, analyzer, config):
    """Music mode's brightness: the music, shaped. After `silence_s` of silence on the
    line-in it fades over SILENCE_FADE_S to `amplitude` (as in pattern mode), and goes
    straight back to the music as soon as there's sound again."""
    brightness = shape_brightness(level, config)
    if config['silence_s'] <= 0:
        return brightness
    idle = min(1.0, max(0.0, (analyzer.silent_s - config['silence_s']) / SILENCE_FADE_S))
    return brightness + idle * (config['amplitude'] - brightness)


def pulse_brightness(position, pulsewidth):
    """Triangle wave used by pulse mode."""
    interp = position % pulsewidth
    if interp > pulsewidth / 2:
        return 1 - interp / float(pulsewidth)
    return interp / float(pulsewidth)


# ------------------------------------------------------------------ images

class ImageFrames:
    """Pictures and GIFs mapped onto the LEDs' positions on the tree (map.py).

    LEDs that map.py doesn't list stay dark in image mode.
    """

    def __init__(self):
        from map import index_coord_map   # written by tools/map_leds.py
        indices = numpy.array(list(index_coord_map.keys()))
        coords = numpy.array(list(index_coord_map.values()), dtype=float)
        self._min = coords.min(axis=0)
        self._span = coords.max(axis=0) - self._min
        keep = indices < NUM_LEDS
        self._coords = coords[keep]
        self._indices = indices[keep]
        self.loaded_path = None
        self.frames = None
        self._failed_path = None

    def _render(self, rgb_image):
        width, height = rgb_image.size
        scaled = (self._coords - self._min) / self._span * (width - 1, height - 1)
        xs = scaled[:, 0].astype(int)
        ys = scaled[:, 1].astype(int)
        pixels = numpy.asarray(rgb_image)
        frame = numpy.zeros((NUM_LEDS, 3), dtype=numpy.int32)
        frame[self._indices] = pixels[ys, xs]
        return frame.reshape(-1)

    def load(self, path):
        """Return a list of frames, each NUM_SUBPIXELS long."""
        frames = []
        with Image.open(path) as image:
            for i in range(getattr(image, 'n_frames', 1)):
                image.seek(i)
                frames.append(self._render(image.convert('RGB')))
        return frames

    def get(self, path):
        """Frames for `path`, loading them if the path changed. None if it can't be loaded."""
        if path != self.loaded_path and path != self._failed_path:
            logger.info('Loading image %s', path)
            try:
                self.frames = self.load(path)
                self.loaded_path = path
                self._failed_path = None
            except Exception as e:
                logger.error("Can't load image %s: %s", path, e)
                self._failed_path = path
                return None
        return self.frames if path == self.loaded_path else None


# ------------------------------------------------------------------ frames

def repeat_pattern(colors):
    """Repeat a list of colours along the whole strip."""
    pattern = [to_byte(value) for color in colors for value in color]
    repeats = -(-NUM_SUBPIXELS // len(pattern))
    return numpy.array((pattern * repeats)[:NUM_SUBPIXELS], dtype=numpy.float64)


class FrameBuilder:
    """Builds the bytes sent to the Arduino for each frame."""

    def __init__(self, rng=None):
        self.position = 0      # moves the runners and drives pulse mode
        self.frame_count = 0   # steps through GIF frames
        self._rng = rng if rng is not None else numpy.random.default_rng()

    def build(self, colors, brightness, config, image_frames=None):
        """colors: the pattern, already scaled by brightness.

        Returns NUM_SUBPIXELS colour bytes (r, g, b per LED), each 0 to MAX_COLOR.
        """
        with numpy.errstate(all='ignore'):
            if image_frames:
                frame = numpy.array(image_frames[(self.frame_count // config['gif_delay'])
                                                 % len(image_frames)], dtype=numpy.float64)
                amount = config['amplitude'] if config['mode'] == 'static' else brightness
                frame = numpy.trunc(numpy.minimum(255, frame * amount))
            else:
                frame = repeat_pattern(colors)

            speed = 2
            # Runners would cover up a picture, so they only run over the patterns.
            if config['use_runners'] and not image_frames:
                speed = config['runner_speed']
                starts = self.position + config['runner_distance'] * numpy.arange(config['num_runners'])
                leds = (starts[:, None] + numpy.arange(config['runner_length'])[None, :]) % NUM_LEDS
                frame.reshape(NUM_LEDS, 3)[leds.ravel()] = min(255, 2 * int(255 * brightness))

            # Music mode always twinkles, patterns and pictures alike.
            if config['shimmer'] or config['mode'] == 'music':
                noise = numpy.repeat(self._rng.normal(0, 5, NUM_LEDS), 3)
                frame = numpy.trunc(frame + noise)

            frame = numpy.clip(frame, 0, MAX_COLOR).astype(numpy.uint8)

        self.position += speed
        self.frame_count += 1
        return frame.tobytes()


# ------------------------------------------------------------- Pixelblaze

class PixelBlaze:
    """One Pixelblaze, fed from a background thread.

    send() never blocks, so a Pixelblaze that is slow or offline can't stall
    the main LEDs. While it's offline, colours are dropped and a reconnect is
    tried every retry_interval seconds.
    """

    def __init__(self, name, address, connect=create_connection,
                 retry_interval=PIXELBLAZE_RETRY_INTERVAL):
        self.name = name
        self.address = address
        self._connect_to = connect
        self._retry_interval = retry_interval
        self._ws = None
        self._pending = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._reported_down = False
        threading.Thread(target=self._run, name='pixelblaze-' + name, daemon=True).start()

    def send(self, colors, adjust):
        payload = json.dumps({'setVars': {
            'adjust': adjust,
            'numColors': len(colors),
            'colorList': [float(value) for color in colors for value in color],
        }})
        with self._lock:
            self._pending = payload
        self._wake.set()

    def _connect(self):
        try:
            self._ws = self._connect_to('ws://' + self.address, timeout=PIXELBLAZE_TIMEOUT)
        except Exception as e:
            self._ws = None
            if not self._reported_down:
                logger.warning("Can't reach Pixelblaze %s at %s (%s); retrying every %d s",
                               self.name, self.address, e, self._retry_interval)
                self._reported_down = True
            return False
        logger.info('Connected to Pixelblaze %s at %s', self.name, self.address)
        self._reported_down = False
        return True

    def _disconnect(self):
        try:
            self._ws.close()
        except Exception:
            pass
        self._ws = None

    def _run(self):
        while True:
            if self._ws is None and not self._connect():
                time.sleep(self._retry_interval)
                continue
            self._wake.wait()
            self._wake.clear()
            with self._lock:
                payload, self._pending = self._pending, None
            if payload is None:
                continue
            try:
                self._ws.send(payload)
            except Exception as e:
                logger.warning('Lost connection to Pixelblaze %s (%s)', self.name, e)
                self._disconnect()   # the next loop reconnects straight away


def start_pixelblazes(path=NETWORK_FILE):
    network_config = configparser.ConfigParser()
    network_config.read(path)
    pixelblazes = []
    for name in PIXELBLAZE_SECTIONS:
        try:
            enabled = network_config.getboolean(name, 'enabled', fallback=False)
            address = network_config.get(name, 'address', fallback='')
        except ValueError as e:
            logger.warning('Bad [%s] section in %s: %s', name, path, e)
            continue
        if not enabled:
            logger.info('%s is disabled in %s', name, path)
        elif not address:
            logger.warning('%s has no address in %s', name, path)
        else:
            pixelblazes.append(PixelBlaze(name, address))
    return pixelblazes


# ---------------------------------------------------------------- heartbeat

class Heartbeat:
    """Writes "<pid>\\n<unix time>\\n" to status.log once a second for the website."""

    def __init__(self, path=STATUS_FILE):
        self.path = path
        self.pid = os.getpid()
        self._last = None
        self._failed = False

    def beat(self):
        now = int(time.time())
        if now == self._last:
            return
        self._last = now
        temp_path = self.path + '.tmp'
        try:
            with open(temp_path, 'w') as fd:
                fd.write('{}\n{}\n'.format(self.pid, now))
            os.replace(temp_path, self.path)
            self._failed = False
        except OSError as e:
            if not self._failed:
                logger.warning("Can't write %s: %s", self.path, e)
                self._failed = True


# --------------------------------------------------------------- main loop

class Arduino:
    """The serial link to the Arduino. Works with both firmware protocols (see START_BYTE)."""

    def __init__(self, port=SERIAL_PORT):
        self._next_send = 0.0
        self._ack_pending = False
        self._missed_acks = 0
        self._last_missed_report = None
        self.serial = self._open(port, SERIAL_BAUD)
        # Opening the port restarts the Arduino, which then introduces itself.
        logger.info('Waiting for the Arduino on %s...', port)
        greeting = self._readline()
        logger.info('Arduino says: %s', greeting or '(nothing within 5 seconds)')
        self.serial.timeout = 0.5
        second_line = self._readline()
        if second_line == PROTOCOL_2_GREETING:
            self.protocol = 2
        elif greeting:
            self.protocol = 1    # the old firmware's second line is its buffer size
        else:
            self.protocol = 2 if self._answers_protocol_2() else 1
        logger.info('Arduino firmware uses protocol %d', self.protocol)

    @staticmethod
    def _open(port, baud):
        try:
            # exclusive: a second copy of this script can't open the port and
            # mix its frames in with ours.
            return serial.Serial(port, baud, write_timeout=SERIAL_WRITE_TIMEOUT,
                                 timeout=5, exclusive=True)
        except serial.SerialException as e:
            logger.error("Can't open %s (%s). Is another copy of led_interface.py running?", port, e)
            sys.exit(1)

    def _readline(self):
        return self.serial.readline().decode('ascii', errors='replace').strip()

    def _answers_protocol_2(self):
        """No greeting (the Arduino didn't restart?): ask for the palette and see if it answers."""
        self.serial.reset_input_buffer()
        self.serial.write(bytes([START_BYTE, 2]))
        self.serial.timeout = ACK_TIMEOUT
        return ACK_BYTE in self.serial.read(1)

    # ---- protocol 2

    def _wait_for_ack(self):
        self.serial.timeout = ACK_TIMEOUT
        answer = self.serial.read(1)
        extra = self.serial.read(self.serial.in_waiting) if self.serial.in_waiting else b''
        self._ack_pending = False
        if not answer:
            self._missed_ack()
        elif (answer + extra).strip(ACK_BYTE):
            # Text means it printed its greeting again, i.e. it restarted.
            logger.warning('Unexpected bytes from the Arduino (did it restart?): %r', answer + extra)

    def _missed_ack(self):
        """The Arduino didn't answer a frame, so it lost some of it. Warn at most once a minute."""
        self._missed_acks += 1
        now = time.monotonic()
        if self._last_missed_report is None or now - self._last_missed_report >= MISSED_ACK_REPORT:
            logger.warning('%d frame(s) not acknowledged by the Arduino since the last report '
                           '(bytes lost on the serial link)', self._missed_acks)
            self._missed_acks = 0
            self._last_missed_report = now

    def _send_message(self, message):
        if self._ack_pending:
            self._wait_for_ack()
        try:
            self.serial.write(message)
        except serial.SerialTimeoutException:
            logger.warning('Serial write timed out; dropping the frame')
            self.serial.reset_output_buffer()
            return
        self._ack_pending = True

    # ---- protocol 1

    def _write(self, data, gap):
        wait = self._next_send - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.serial.write(data)
        self.serial.flush()   # returns once every byte has gone out
        self._next_send = time.monotonic() + gap

    def resync(self):
        """Make sure the Arduino's next byte is the start of a frame (protocol 1 only)."""
        if self.protocol == 2:
            return    # every message starts with START_BYTE already
        logger.info('Resyncing the Arduino')
        self._write(bytes([RESYNC_BYTE]) * FRAME_LENGTH, RESYNC_SETTLE)

    # ----

    def send(self, colors):
        """Show one frame: NUM_SUBPIXELS colour bytes from FrameBuilder.build()."""
        if self.protocol == 2:
            self._send_message(bytes([START_BYTE, FRAME_COMMAND]) + colors)
            return
        try:
            self._write(bytes([FRAME_COMMAND]) + colors, SHOW_GAP)
        except serial.SerialTimeoutException:
            # Part of the frame may be stuck or lost, so the Arduino has
            # probably lost its place.
            logger.warning('Serial write timed out; resyncing the Arduino')
            self.serial.reset_output_buffer()
            self.resync()

    def close(self):
        self.serial.close()


def run():
    logger.info('Starting LED strip interface (pid %d)', os.getpid())
    # Open the Arduino first, so a second copy exits before touching status.log.
    arduino = Arduino()
    heartbeat = Heartbeat()
    heartbeat.beat()
    arduino.resync()
    pixelblazes = start_pixelblazes()
    config_file = ConfigFile()
    images = ImageFrames()
    frames = FrameBuilder()
    bass = BassAnalyzer()
    audio = AudioInput()
    reported_problems = 0
    last_problem_report = time.monotonic()

    custom_colors = read_custom_colors()
    last_pattern_change = time.time()
    frame_number = 0
    swap = False
    stalls = 0

    try:
        while True:
            audio.open()
            pattern = FIRST_PATTERN
            waiting = False
            logger.info('Audio stream started')

            while audio.is_active():
                heartbeat.beat()
                config = config_file.reload()

                if not audio.got_audio:
                    if not waiting:
                        logger.info('Waiting for audio...')
                        waiting = True
                    time.sleep(0.01)
                    continue
                waiting = False

                now = time.time()
                if now - last_pattern_change > config['pattern_time']:
                    pattern = (pattern + 1) % len(PATTERNS)
                    logger.debug('Pattern is now %d', pattern)
                    last_pattern_change = now

                # The stream sometimes stops delivering audio; restart it if so.
                if now - audio.last_callback > STREAM_TIMEOUT:
                    logger.warning('No audio for %.2f s', now - audio.last_callback)
                    stalls += 1
                    if stalls > MAX_STALLS:
                        stalls = 0
                        break

                # Every 40 frames, swap the colour order and re-read the custom colours.
                if frame_number == 20:
                    swap = not swap
                    custom_colors = read_custom_colors()
                frame_number = (frame_number + 1) % 40

                try:
                    level = bass.process(audio.take(), config)
                except (ArithmeticError, ValueError) as e:
                    logger.error('Audio maths failed (%s); restarting the stream', e)
                    break

                if time.monotonic() - last_problem_report >= AUDIO_PROBLEM_REPORT:
                    if audio.problems > reported_problems:
                        logger.warning('%d audio buffer(s) overran or underran in the last %d s',
                                       audio.problems - reported_problems, AUDIO_PROBLEM_REPORT)
                    reported_problems = audio.problems
                    last_problem_report = time.monotonic()

                if config['mode'] == 'music':
                    brightness = music_brightness(level, bass, config)
                elif config['mode'] == 'pulse':
                    brightness = pulse_brightness(frames.position, config['pulsewidth'])
                else:
                    brightness = config['amplitude']
                brightness *= config['global_brightness']

                full_colors = pattern_colors(pattern, custom_colors)
                if swap:
                    full_colors.reverse()
                colors = [tuple(value * brightness for value in color) for color in full_colors]

                for pixelblaze in pixelblazes:
                    pixelblaze.send(colors if config['wireless_music'] else full_colors,
                                    config['adjust'])

                image_frames = images.get(config['image_path']) if config['load_image'] else None
                arduino.send(frames.build(colors, brightness, config, image_frames))

            logger.warning('Restarting the audio stream')
            audio.close()
    finally:
        audio.terminate()
        arduino.close()


def main():
    logging.basicConfig(stream=sys.stdout, level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    # Any maths error in the audio processing raises, so the stream gets restarted.
    numpy.seterr(all='raise')
    # Let systemd's stop (SIGTERM) close the audio stream and serial port cleanly.
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    try:
        run()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
