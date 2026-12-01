#!/usr/bin/env python3
"""Show how the lights would react to a recording, frame by frame.

Runs led_interface.BassAnalyzer over a WAV file exactly as the lights do and
prints one line per frame: the brightness as a bar, and KICK where a kick
drum was detected. Use it to tune the music-mode settings without watching
the tree.

Record from the line-in (stop the lights first; only one program can use the
sound card), then analyse:

    sudo systemctl stop led-strips
    arecord -D default -f S16_LE -r 32000 -c 2 -d 30 ~/clip.wav
    sudo systemctl start led-strips
    venv/bin/python tools/bass_meter.py ~/clip.wav
    venv/bin/python tools/bass_meter.py ~/clip.wav --set kick_sensitivity=1.4 --set gamma=2.5

Settings come from config.json (falling back to the defaults); --set overrides
them for this run only. Record a few seconds with the music stopped (just the
line-in's hiss) and run it with --noise to get a value for noise_floor.
"""

import argparse
import os
import sys

import numpy
from scipy.io import wavfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import led_interface as li  # noqa: E402

BAR_WIDTH = 50


def load(path):
    rate, data = wavfile.read(path)
    if data.dtype.kind == 'i':
        data = data / float(numpy.iinfo(data.dtype).max)
    elif data.dtype.kind == 'u':
        data = (data / float(numpy.iinfo(data.dtype).max)) * 2 - 1
    data = data.astype(numpy.float64)
    if data.ndim == 2:
        data = data.mean(axis=1)
    return rate, data


def settings(overrides):
    config_file = li.ConfigFile(os.path.join(REPO, 'config.json'))
    config = dict(config_file.reload())
    for item in overrides:
        key, _, value = item.partition('=')
        if key not in li.DEFAULT_CONFIG:
            sys.exit('Unknown setting: ' + key)
        try:
            config[key] = li._convert_setting(key, value, li.DEFAULT_CONFIG[key])
        except (TypeError, ValueError) as e:
            sys.exit('Bad value for {}: {}'.format(key, e))
    config['mode'] = 'music'
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('wav')
    parser.add_argument('--set', action='append', default=[], metavar='KEY=VALUE',
                        help='override a setting for this run')
    parser.add_argument('--fps', type=float, default=20, help='frames a second (default 20, as the lights run)')
    parser.add_argument('--noise', action='store_true',
                        help='the recording is the line-in with no music: suggest a noise_floor')
    parser.add_argument('--quiet', action='store_true', help='only print the summary')
    args = parser.parse_args()

    numpy.seterr(all='raise')   # as the lights run
    rate, mono = load(args.wav)
    config = settings(args.set)
    analyzer = li.BassAnalyzer(rate)
    step = max(1, int(rate / args.fps))
    shown, envelopes = [], []
    for frame, start in enumerate(range(0, len(mono) - step + 1, step)):
        kicks_before = analyzer.kicks
        brightness = li.shape_brightness(analyzer.process(mono[start:start + step], config), config)
        shown.append(brightness)
        envelopes.append(analyzer.envelope)
        if not args.quiet:
            bar = '#' * int(round(brightness * BAR_WIDTH))
            kick = ' KICK' if analyzer.kicks > kicks_before else ''
            print(f'{start / rate:7.2f}s {bar:<{BAR_WIDTH}} {brightness:4.2f}  '
                  f'bass {analyzer.envelope:.4f}{kick}')

    seconds = len(mono) / rate
    shown = numpy.array(shown)
    envelopes = numpy.array(envelopes)
    print(f'\n{seconds:.1f} s, {len(shown)} frames at {args.fps:g} fps, rate {rate} Hz')
    print(f'kicks: {analyzer.kicks} ({analyzer.kicks / seconds * 60:.0f} a minute)')
    print('brightness: median {:.2f}, 10% of frames below {:.2f}, 10% above {:.2f}'.format(
        *numpy.percentile(shown, [50, 10, 90])))
    print('bass (kick-band RMS): median {:.4f}, 99th percentile {:.4f}, max {:.4f}'.format(
        *numpy.percentile(envelopes, [50, 99, 100])))
    if args.noise:
        # Skip the first half second: the filter settling and the click as recording starts.
        settled = envelopes[int(0.5 * args.fps):]
        suggestion = 1.5 * settled.max()
        print(f'loudest hiss after the first 0.5 s: {settled.max():.6f}')
        print(f'\nSuggested noise_floor: {suggestion:.6f}  (./set_config.py noise_floor {suggestion:.6f})')


if __name__ == '__main__':
    main()
