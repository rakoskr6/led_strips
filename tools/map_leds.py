#!/usr/bin/env python3
"""Find where each LED hangs on the tree with a webcam, and write map.py for image mode.

The webcam has to stay still for the whole scan and see the whole tree from the
side people look at. A dark room works best. Nobody needs to be at the tree.

The website's Mapping page does all of this with buttons (the `web` command
below, through setup/led-mapper@.service). By hand:

1. Check the framing. Lights every LED dim white and saves one photo:

       sudo systemctl stop led-strips
       venv/bin/python tools/map_leds.py photo
       sudo systemctl start led-strips

2. Scan. Lights one LED at a time and saves a photo of each, plus photos with
   every LED off to compare against (a few minutes for all of them):

       sudo systemctl stop led-strips
       venv/bin/python tools/map_leds.py scan
       sudo systemctl start led-strips

   `--leds 120-140 --out ~/led_map/<scan>` re-takes some LEDs into an earlier scan.

3. Build. Finds the LED in each photo and writes map.py plus a preview with
   every LED's number drawn where it was found. Needs no camera or Arduino, so it
   can be re-run with other settings as often as you like:

       venv/bin/python tools/map_leds.py build ~/led_map/<scan>

LEDs the camera can't see (behind the tree, or not on it) are listed in map.py
as `hidden_leds`. With `--hidden guess` (the default) image mode still lights
them, at a position guessed from their neighbours along the strip, so the back
of the tree shows roughly what the front does. `--hidden dark` leaves them dark.
"""

import argparse
import datetime
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time

import numpy
from PIL import Image, ImageChops, ImageDraw
from scipy import ndimage

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import led_interface as li  # noqa: E402

SCAN_ROOT = os.path.join(os.path.expanduser('~'), 'led_map')
SCAN_INFO = 'scan.json'
WIDTH, HEIGHT = 1280, 720         # asked of the webcam; it may pick something close
LIT_LEVEL = 120                   # brightness of the LED being found (of MAX_COLOR); brighter blooms more
PHOTO_LEVEL = 20                  # every LED in the framing photo
SETTLE_FRAMES = 4                 # frames thrown away after a change, so the photo isn't an old one
DARK_EVERY = 50                   # re-take the all-off photo this often, in case the room's light changes

# Finding the LED in a photo
BLUR = 2.0                        # pixels; smooths out sensor noise and single hot pixels
MIN_PEAK = 25                     # the lit spot must be at least this much brighter (0-255) than when off...
NOISE_RATIO = 8                   # ...and this many times the photo's noise
JUMP_RATIO = 6                    # an LED this many typical steps from both its neighbours is a reflection
SPOT_WINDOW = 60                  # pixels each way from the brightest point that the spot can reach


# ---------------------------------------------------------------- camera + LEDs

class MapError(Exception):
    """Something the person running the mapper has to fix; the message says what."""


def no_progress(step, done=0, total=0):
    pass


def check_service_stopped():
    state = subprocess.run(['systemctl', 'is-active', 'led-strips'],
                           capture_output=True, text=True).stdout.strip()
    if state == 'active':
        sys.exit('The lights are running and have the Arduino. Stop them first:\n'
                 '    sudo systemctl stop led-strips\n'
                 'and start them again afterwards with: sudo systemctl start led-strips')


class Camera:
    """A webcam: /dev/video0 on the Pi (V4L2), or a number (0, 1, ...) on Windows (DirectShow).

    settle: also throw frames away for at least this many seconds after a change.
    Windows keeps a few frames queued, so a fixed number of frames isn't enough there.
    rotate: degrees to turn each photo anticlockwise, for a camera that isn't upright.
    """

    def __init__(self, device, exposure=None, settle=0.0, rotate=0):
        import cv2
        self.cv2 = cv2
        self.settle = settle
        self.rotate = rotate
        windows = sys.platform == 'win32'
        if isinstance(device, str) and device.isdigit():
            device = int(device)
        self.capture = cv2.VideoCapture(device, cv2.CAP_DSHOW if windows else cv2.CAP_V4L2)
        if not self.capture.isOpened():
            hint = 'try --camera 0 or 1' if windows else 'v4l2-ctl --list-devices'
            raise MapError("Can't open the webcam {}. Is it plugged in? ({})".format(device, hint))
        self.capture.set(cv2.CAP_PROP_FRAME_WIDTH, WIDTH)
        self.capture.set(cv2.CAP_PROP_FRAME_HEIGHT, HEIGHT)
        self.capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        if exposure is not None:
            # V4L2: 1 = manual, 3 = automatic; units depend on the camera (often 100 µs steps).
            # DirectShow: 0.25 = manual; exposure is log2 of seconds (-6 = 1/64 s).
            self.capture.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25 if windows else 1)
            self.capture.set(cv2.CAP_PROP_EXPOSURE, exposure)
        for _ in range(30):               # let the exposure and white balance settle
            self.capture.read()
        frame = self.take()
        logging.info('Webcam %s: %dx%d', device, frame.width, frame.height)

    def take(self):
        """A fresh photo as a PIL image, taken after whatever the LEDs just changed to."""
        start = time.monotonic()
        for _ in range(SETTLE_FRAMES):
            self.capture.grab()
        while time.monotonic() - start < self.settle:
            self.capture.grab()
        ok, frame = self.capture.read()
        if not ok:
            raise MapError('The webcam stopped giving pictures')
        image = Image.fromarray(self.cv2.cvtColor(frame, self.cv2.COLOR_BGR2RGB))
        return image.rotate(self.rotate, expand=True) if self.rotate else image

    def close(self):
        self.capture.release()


class Strip:
    def __init__(self, port):
        self.arduino = li.Arduino(port)

    def show(self, levels):
        """levels: one brightness (0-MAX_COLOR) per LED, shown white. Returns once it's on the strip."""
        colors = numpy.repeat(numpy.asarray(levels, dtype=numpy.uint8), 3).tobytes()
        self.arduino.send(colors)
        if self.arduino.protocol == 2:
            self.arduino._wait_for_ack()  # the Arduino answers once it has drawn the frame
        else:
            time.sleep(li.SHOW_GAP)

    def one(self, led, level=LIT_LEVEL):
        levels = numpy.zeros(li.NUM_LEDS)
        levels[led] = level
        self.show(levels)

    def off(self):
        self.show(numpy.zeros(li.NUM_LEDS))

    def close(self):
        self.off()
        self.arduino.close()


def parse_leds(text):
    leds = []
    for part in text.split(','):
        first, _, last = part.partition('-')
        leds.extend(range(int(first), int(last or first) + 1))
    if not leds or min(leds) < 0 or max(leds) >= li.NUM_LEDS:
        raise argparse.ArgumentTypeError('LEDs go from 0 to {}'.format(li.NUM_LEDS - 1))
    return leds


def parse_box(text):
    """'x0,y0,x1,y1' -> (x0, y0, x1, y1), an area of the photos in pixels."""
    try:
        x0, y0, x1, y1 = (int(v) for v in text.split(','))
    except ValueError:
        raise argparse.ArgumentTypeError('an area is x0,y0,x1,y1, e.g. 0,180,95,680')
    if x1 <= x0 or y1 <= y0 or min(x0, y0) < 0:
        raise argparse.ArgumentTypeError('x1 and y1 must be bigger than x0 and y0')
    return x0, y0, x1, y1


def open_hardware(args, progress):
    """The Arduino and the webcam; the caller closes both."""
    progress('Connecting to the Arduino')
    strip = Strip(args.port)
    try:
        progress('Starting the webcam')
        return strip, Camera(args.camera, args.exposure)
    except BaseException:
        strip.close()
        raise


def photo(args, progress=no_progress, hardware=open_hardware):
    """Light every LED at args.level and save one photo to args.out. Returns its path.

    hardware(args, progress) gives the (strip, camera) to use; tools/map_remote.py
    passes one that lights the LEDs on the Pi over SSH.
    """
    out = args.out or os.path.join(SCAN_ROOT, 'framing.jpg')
    os.makedirs(os.path.dirname(out), exist_ok=True)
    strip, camera = hardware(args, progress)
    try:
        progress('Taking the photo')
        strip.show(numpy.full(li.NUM_LEDS, args.level))
        camera.take().save(out, quality=92)
    finally:
        camera.close()
        strip.close()
    return out


def scan(args, progress=no_progress, hardware=open_hardware):
    """Photograph each LED in args.leds into the folder args.out (made up if None). Returns the folder."""
    out = args.out or os.path.join(SCAN_ROOT, datetime.datetime.now().strftime('%Y-%m-%d_%H%M'))
    os.makedirs(out, exist_ok=True)
    strip, camera = hardware(args, progress)
    try:
        strip.show(numpy.full(li.NUM_LEDS, PHOTO_LEVEL))
        camera.take().save(os.path.join(out, 'overview.jpg'), quality=92)
        for count, led in enumerate(args.leds):
            if count % DARK_EVERY == 0:
                strip.off()
                camera.take().save(os.path.join(out, 'dark_{:03d}.jpg'.format(led)), quality=95)
            strip.one(led, args.level)
            camera.take().save(os.path.join(out, 'led_{:03d}.jpg'.format(led)), quality=95)
            progress('Photographing LED {}'.format(led), count + 1, len(args.leds))
    finally:
        camera.close()
        strip.close()
    info_path = os.path.join(out, SCAN_INFO)
    info = {}
    if os.path.exists(info_path):
        with open(info_path) as fd:
            info = json.load(fd)
    info.setdefault('scans', []).append({'time': datetime.datetime.now().isoformat(timespec='seconds'),
                                         'leds': '{}-{}'.format(min(args.leds), max(args.leds)),
                                         'count': len(args.leds), 'level': args.level,
                                         'camera': str(args.camera), 'exposure': args.exposure,
                                         'from': getattr(args, 'source', 'pi')})
    with open(info_path, 'w') as fd:
        json.dump(info, fd, indent=1)
    return out


# ---------------------------------------------------------------- finding the LEDs

def brightness(image):
    """Per-pixel brightness (0-255): the strongest of red, green and blue."""
    red, green, blue = image.convert('RGB').split()
    return numpy.asarray(ImageChops.lighter(ImageChops.lighter(red, green), blue))


def find_spot(lit, dark):
    """Where the LED is in a photo, given the same view with every LED off.

    lit, dark: 2-D brightness arrays. Returns (x, y, strength), or None if
    nothing clearly lit up. x and y are the brightness-weighted centre of the spot.
    """
    diff = numpy.clip(lit.astype(numpy.float32) - dark, 0, None)
    # Look for the brightest point at half size (blurring the whole photo at
    # full size takes ~0.5 s on the Pi 3)...
    h, w = diff.shape[0] // 2, diff.shape[1] // 2
    small = ndimage.gaussian_filter(diff[:2 * h, :2 * w].reshape(h, 2, w, 2).mean(axis=(1, 3)), BLUR / 2)
    y, x = numpy.unravel_index(numpy.argmax(small), small.shape)
    peak = float(small[y, x])
    sample = small[::2, ::2]              # plenty of pixels to measure the noise
    noise = float(numpy.median(numpy.abs(sample - numpy.median(sample)))) * 1.4826
    if peak < MIN_PEAK or peak < NOISE_RATIO * noise:
        return None
    # ...then find the centre at full size, in a window around it: the part of
    # the spot connected to the brightest point and at least half as bright.
    top, left = max(2 * y - SPOT_WINDOW, 0), max(2 * x - SPOT_WINDOW, 0)
    window = ndimage.gaussian_filter(diff[top:2 * y + SPOT_WINDOW + 2, left:2 * x + SPOT_WINDOW + 2], BLUR)
    wy, wx = numpy.unravel_index(numpy.argmax(window), window.shape)
    labels, _ = ndimage.label(window >= window[wy, wx] / 2)
    cy, cx = ndimage.center_of_mass(window * (labels == labels[wy, wx]))
    return float(cx + left), float(cy + top), peak


def drop_jumps(found):
    """Remove LEDs far from both strip neighbours while those neighbours are close together.

    Those are usually a reflection (a window, an ornament) rather than the LED.
    found: {led: (x, y)}. Returns the LEDs removed.
    """
    leds = sorted(found)
    steps = [numpy.hypot(*numpy.subtract(found[b], found[a])) for a, b in zip(leds, leds[1:]) if b == a + 1]
    if len(steps) < 5:
        return []
    typical = max(float(numpy.median(steps)), 1.0)
    jumps = []
    for led in leds:
        before, after = found.get(led - 1), found.get(led + 1)
        if before is None or after is None:
            continue
        here = found[led]
        if (numpy.hypot(*numpy.subtract(here, before)) > JUMP_RATIO * typical
                and numpy.hypot(*numpy.subtract(here, after)) > JUMP_RATIO * typical
                and numpy.hypot(*numpy.subtract(before, after)) <= 3 * typical):
            jumps.append(led)
    for led in jumps:
        del found[led]
    return jumps


def guess_hidden(found, num_leds=li.NUM_LEDS):
    """Positions for the LEDs not found: evenly spaced between the nearest found LEDs
    on either side along the strip (or the same spot as the nearest one, at the ends)."""
    known = sorted(found)
    guesses = {}
    if not known:
        return guesses
    for led in range(num_leds):
        if led in found:
            continue
        before = max((k for k in known if k < led), default=None)
        after = min((k for k in known if k > led), default=None)
        if before is None:
            guesses[led] = found[after]
        elif after is None:
            guesses[led] = found[before]
        else:
            t = (led - before) / (after - before)
            guesses[led] = tuple(numpy.add(found[before], t * numpy.subtract(found[after], found[before])))
    return guesses


def load_scan(scan_dir, progress=no_progress):
    """Yields (led, lit brightness, dark brightness) for every LED photo in a scan."""
    darks = sorted(int(name[5:8]) for name in os.listdir(scan_dir)
                   if name.startswith('dark_') and name.endswith('.jpg'))
    leds = sorted(int(name[4:7]) for name in os.listdir(scan_dir)
                  if name.startswith('led_') and name.endswith('.jpg'))
    if not darks or not leds:
        raise MapError('No scan photos in ' + scan_dir)
    dark_cache = {}
    for count, led in enumerate(leds):
        progress('Finding LED {} in its photo'.format(led), count, len(leds))
        # The all-off photo taken most recently before this LED (the nearest one for re-takes)
        ref = max((d for d in darks if d <= led), default=darks[0])
        if ref not in dark_cache:
            dark_cache.clear()
            with Image.open(os.path.join(scan_dir, 'dark_{:03d}.jpg'.format(ref))) as image:
                dark_cache[ref] = brightness(image)
        with Image.open(os.path.join(scan_dir, 'led_{:03d}.jpg'.format(led))) as image:
            yield led, brightness(image), dark_cache[ref]


def write_map(path, found, guesses, hidden, size, source):
    """map.py: index_coord_map {led: (x, y)} in photo pixels, y going down."""
    positions = dict(found)
    positions.update(guesses)
    lines = [
        '"""Where each LED is on the tree, for image mode (led_interface.ImageFrames).',
        '',
        'Written by tools/map_leds.py on {} from {}.'.format(datetime.date.today().isoformat(), source),
        'x, y are pixels in the {}x{} webcam photo, y going down. LEDs not listed stay dark.'.format(*size),
        '"""',
        '',
        '# LEDs the camera could not see. If they are in index_coord_map, their',
        '# position is a guess from their neighbours along the strip.',
        'hidden_leds = {}'.format(sorted(hidden)),
        '',
        'index_coord_map = {',
    ]
    for led in sorted(positions):
        x, y = positions[led]
        lines.append('    {}: ({}, {}),'.format(led, int(round(x)), int(round(y))))
    lines += [
        '}',
        '',
        '# The older form, kept for code that still reads it. Two LEDs on the same',
        '# pixel keep only one entry here, so prefer index_coord_map.',
        'coord_index_map = {xy: led for led, xy in index_coord_map.items()}',
        '',
    ]
    with open(path, 'w') as fd:
        fd.write('\n'.join(lines))


def draw_preview(path, background, found, guesses, ignore=()):
    image = background.convert('RGB')
    image = Image.blend(image, Image.new('RGB', image.size), 0.5)
    draw = ImageDraw.Draw(image)
    for box in ignore:
        draw.rectangle(box, outline=(255, 220, 0))
    for positions, color in ((guesses, (255, 80, 80)), (found, (80, 255, 80))):
        for led, (x, y) in positions.items():
            draw.ellipse((x - 3, y - 3, x + 3, y + 3), outline=color)
            draw.text((x + 4, y - 6), str(led), fill=color)
    image.save(path, quality=92)


def build(args, progress=no_progress):
    """Find the LEDs in the scan folder args.scan and write the map to args.map.

    Returns a summary: how many were found, and which were dim, reflections or not seen.
    """
    found, strength = {}, {}
    size = None
    ignore = getattr(args, 'ignore', None) or []
    for led, lit, dark in load_scan(args.scan, progress):
        size = lit.shape[1], lit.shape[0]
        if ignore:
            lit = lit.copy()
            for x0, y0, x1, y1 in ignore:     # nothing there counts as lighting up
                lit[y0:y1, x0:x1] = dark[y0:y1, x0:x1]
        spot = find_spot(lit, dark)
        if spot:
            found[led] = spot[:2]
            strength[led] = spot[2]
    if not found:
        raise MapError('No LED found in any photo. Is the camera pointed at the tree, and do the LEDs '
                       'light up in the led_*.jpg photos?')
    for led in getattr(args, 'hide', None) or []:
        found.pop(led, None)
        strength.pop(led, None)
    progress('Writing the map')
    jumps = drop_jumps(found)
    hidden = set(range(li.NUM_LEDS)) - set(found)
    guesses = guess_hidden(found) if args.hidden == 'guess' else {}

    out = args.map or os.path.join(REPO, 'map.py')
    write_map(out, found, guesses, hidden, size, os.path.basename(os.path.normpath(args.scan)))
    overview = os.path.join(args.scan, 'overview.jpg')
    background = Image.open(overview) if os.path.exists(overview) else Image.new('RGB', size)
    preview = os.path.join(args.scan, 'map_preview.jpg')
    draw_preview(preview, background, found, guesses, ignore)
    median = numpy.median(list(strength.values()))
    return {
        'found': len(found),
        'total': li.NUM_LEDS,
        'dim': ranges(sorted(led for led, s in strength.items() if s < 0.25 * median)),
        'reflections': ranges(jumps),
        'not_seen': ranges(sorted(hidden)),
        'hidden': args.hidden,
        'map': out,
        'preview': preview,
    }


def print_build(summary):
    print('Found {found} of {total} LEDs; wrote {map}'.format(**summary))
    if summary['dim']:
        print('Dim (maybe seen through branches, check them in the preview):', summary['dim'])
    if summary['reflections']:
        print('Ignored as reflections (far from both neighbours):', summary['reflections'])
    if summary['not_seen']:
        print('Not seen ({}): {}'.format('position guessed' if summary['hidden'] == 'guess' else 'left dark',
                                         summary['not_seen']))
    print('Preview (green = found, red = guessed):', summary['preview'])


def ranges(leds):
    """[1, 2, 3, 7] -> '1-3, 7'"""
    parts = []
    for led in leds:
        if parts and parts[-1][1] == led - 1:
            parts[-1][1] = led
        else:
            parts.append([led, led])
    return ', '.join(str(a) if a == b else '{}-{}'.format(a, b) for a, b in parts)


# ---------------------------------------------------------------- website jobs
#
# The website's Mapping page runs these through setup/led-mapper@.service
# (`systemctl start led-mapper@scan`), which runs as krakos, stops the lights
# while it works and starts them again afterwards. Everything goes in STATE_DIR,
# which the website can read: status.json (polled for progress), framing.jpg,
# and scans/<date>_<time>/ with `latest` pointing at the newest.

STATE_DIR = os.environ.get('LED_MAP_DIR', '/var/lib/led-map')
WEB_SETTINGS = os.path.join(REPO, 'map_settings.json')   # written by the website; not in git
WEB_JOBS = ('photo', 'scan', 'build', 'apply')
KEEP_SCANS = 3                    # older scans are deleted (~50 MB each)
STATUS_EVERY = 0.5                # seconds between status.json updates while busy


def web_settings(path=None):
    """The website's settings, each checked; anything missing or wrong keeps its default."""
    path = path or WEB_SETTINGS
    settings = {'level': LIT_LEVEL, 'exposure': None, 'hidden': 'guess'}
    try:
        with open(path) as fd:
            data = json.load(fd)
    except FileNotFoundError:
        return settings
    except (OSError, ValueError) as e:
        logging.warning("Can't read %s (%s); using the defaults", path, e)
        return settings
    if not isinstance(data, dict):
        return settings
    level = data.get('level')
    if isinstance(level, int) and not isinstance(level, bool) and 1 <= level <= li.MAX_COLOR:
        settings['level'] = level
    exposure = data.get('exposure')
    if isinstance(exposure, (int, float)) and not isinstance(exposure, bool) and 0 < exposure <= 100000:
        settings['exposure'] = float(exposure)
    if data.get('hidden') in ('guess', 'dark'):
        settings['hidden'] = data['hidden']
    return settings


class Status:
    """status.json, which the website polls to show what's happening."""

    def __init__(self, state_dir, job):
        self.path = os.path.join(state_dir, 'status.json')
        self.data = {'job': job, 'state': 'running', 'step': 'Starting', 'done': 0, 'total': 0,
                     'message': '', 'result': None, 'started': time.time()}
        self._last_write = 0.0
        self._write()

    def progress(self, step, done=0, total=0):
        changed = step.split(' ')[0] != self.data['step'].split(' ')[0]
        self.data.update(step=step, done=done, total=total)
        if changed or done == total or time.monotonic() - self._last_write >= STATUS_EVERY:
            self._write()

    def finish(self, state, message, result=None):
        self.data.update(state=state, message=message, result=result, finished=time.time())
        self._write()

    def _write(self):
        self.data['updated'] = time.time()
        tmp = self.path + '.tmp'
        with open(tmp, 'w') as fd:
            json.dump(self.data, fd)
        os.replace(tmp, self.path)
        self._last_write = time.monotonic()


def latest_scan(state_dir):
    link = os.path.join(state_dir, 'latest')
    if not os.path.isdir(link):
        raise MapError('There is no scan yet. Scan the tree first.')
    return os.path.realpath(link)


def build_scan(scan_dir, hidden, progress):
    """Build scan_dir/map.py and remember the summary in scan_dir/summary.json."""
    summary = build(argparse.Namespace(scan=scan_dir, hidden=hidden, map=os.path.join(scan_dir, 'map.py')),
                    progress)
    summary['scan'] = os.path.basename(scan_dir)
    summary['built'] = time.time()
    with open(os.path.join(scan_dir, 'summary.json'), 'w') as fd:
        json.dump(summary, fd)
    return summary


def prune_scans(scans_dir, keep=KEEP_SCANS):
    for name in sorted(os.listdir(scans_dir))[:-keep]:
        shutil.rmtree(os.path.join(scans_dir, name), ignore_errors=True)


def apply_map(scan_dir, repo=REPO):
    """Put the scan's map.py in place for image mode, keeping the old one as map.py.old."""
    source = os.path.join(scan_dir, 'map.py')
    if not os.path.exists(source):
        raise MapError('The latest scan has no map yet. Build it first.')
    return install_map(source, repo)


def install_map(source, repo=REPO):
    """Copy the map.py at source into the repo, keeping the old one as map.py.old.
    Returns how many LEDs it places."""
    namespace = {}
    with open(source) as fd:
        exec(compile(fd.read(), source, 'exec'), namespace)   # our own file; make sure it loads
    if not namespace.get('index_coord_map'):
        raise MapError('The new map is empty')
    target = os.path.join(repo, 'map.py')
    if os.path.exists(target):
        shutil.copyfile(target, target + '.old')
    shutil.copyfile(source, target + '.tmp')
    os.replace(target + '.tmp', target)
    return len(namespace['index_coord_map'])


# ---------------------------------------------------------------- mapping from another computer
#
# tools/map_remote.py takes the photos with a webcam on another computer (a
# laptop or tablet) and lights the LEDs through these two commands, which it
# runs on the Pi over SSH. `serve` reads one command a line on stdin and answers
# each on stdout:
#
#   (on start)          -> ready <NUM_LEDS> <MAX_COLOR>
#   show <hex levels>   -> ok           one byte per LED, shown white; answered once it's on the strip
#   quit                (or end of input: the LEDs go off and the Arduino is let go)
#   anything wrong      -> error <message>
#
# `receive-map` reads a map.py on stdin and puts it in place for image mode.

def lights_active():
    state = subprocess.run(['systemctl', 'is-active', 'led-strips'], capture_output=True, text=True)
    return state.stdout.strip() == 'active'


def set_lights(action):
    """sudo systemctl <action> led-strips, without asking for a password."""
    result = subprocess.run(['sudo', '-n', 'systemctl', action, 'led-strips'], capture_output=True, text=True)
    if result.returncode:
        raise MapError("Couldn't {} the lights ({}). Use the website's buttons, or on the Pi: "
                       'sudo systemctl {} led-strips'.format(action, result.stderr.strip() or 'sudo failed',
                                                            action))


def serve(args, stdin=None, stdout=None, strip_factory=Strip):
    """Light the LEDs as told on stdin (see above). Returns the exit status."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout

    def say(text):
        stdout.write(text + '\n')
        stdout.flush()

    restart = False
    try:
        if args.stop_lights and lights_active():
            logging.info('Stopping the lights while mapping; they start again afterwards')
            set_lights('stop')
            restart = True
        try:
            strip = strip_factory(args.port)
        except SystemExit:      # li.Arduino exits when it can't open the serial port
            say("error Couldn't open the Arduino on {}. Are the lights or the website's mapper "
                'still running?'.format(args.port))
            return 1
        try:
            say('ready {} {}'.format(li.NUM_LEDS, li.MAX_COLOR))
            for line in stdin:
                command, _, rest = line.strip().partition(' ')
                if command == 'quit':
                    break
                if command != 'show':
                    say('error Unknown command {!r}'.format(command))
                    continue
                try:
                    levels = bytes.fromhex(rest)
                except ValueError:
                    say('error The levels are not hex')
                    continue
                if len(levels) != li.NUM_LEDS or max(levels) > li.MAX_COLOR:
                    say('error Expected {} levels of 0-{}'.format(li.NUM_LEDS, li.MAX_COLOR))
                    continue
                strip.show(numpy.frombuffer(levels, dtype=numpy.uint8))
                say('ok')
        finally:
            strip.close()
    except MapError as e:
        say('error ' + str(e))
        return 1
    except (KeyboardInterrupt, BrokenPipeError):
        pass                    # the other computer went away; the LEDs are off already
    finally:
        if restart:
            try:
                set_lights('start')
            except MapError as e:
                logging.error('%s', e)
    return 0


def receive_map(args, stdin=None, repo=REPO):
    """Put the map.py sent on stdin in place, and restart the lights if they're running."""
    data = (stdin or sys.stdin.buffer).read()
    if not data.strip() or len(data) > 1000000:
        raise MapError('No map received')
    tmp = os.path.join(repo, 'map.py.received')
    with open(tmp, 'wb') as fd:
        fd.write(data)
    try:
        count = install_map(tmp, repo)
    finally:
        os.remove(tmp)
    message = 'Image mode now uses the new map ({} LEDs; the old one is map.py.old)'.format(count)
    if args.restart_lights and lights_active():
        set_lights('restart')
        message += '. Lights restarted.'
    elif args.restart_lights:
        message += ". The lights aren't running; they'll use it when they start."
    print(message)


def _hang_up(signum, frame):
    raise KeyboardInterrupt     # the SSH connection dropped


def cli_serve(args):
    signal.signal(signal.SIGTERM, _hang_up)
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, _hang_up)
    sys.exit(serve(args))


def _stop(signum, frame):
    raise KeyboardInterrupt     # systemctl stop: clean up (LEDs off, camera closed) on the way out


def web(args):
    state_dir = args.state_dir
    os.makedirs(state_dir, exist_ok=True)
    signal.signal(signal.SIGTERM, _stop)
    status = Status(state_dir, args.job)
    settings = web_settings()
    hardware = dict(port=li.SERIAL_PORT, camera='/dev/video0', exposure=settings['exposure'])
    try:
        result = None
        if args.job == 'photo':
            photo(argparse.Namespace(level=PHOTO_LEVEL, out=os.path.join(state_dir, 'framing.jpg'), **hardware),
                  status.progress)
            message = 'Framing photo taken'
        elif args.job == 'scan':
            scans = os.path.join(state_dir, 'scans')
            out = os.path.join(scans, datetime.datetime.now().strftime('%Y-%m-%d_%H%M%S'))
            scan(argparse.Namespace(level=settings['level'], leds=list(range(li.NUM_LEDS)), out=out, **hardware),
                 status.progress)
            link = os.path.join(state_dir, 'latest')
            os.symlink(os.path.relpath(out, state_dir), link + '.tmp')
            os.replace(link + '.tmp', link)
            prune_scans(scans)
            result = build_scan(out, settings['hidden'], status.progress)
            message = 'Scan finished: found {found} of {total} LEDs'.format(**result)
        elif args.job == 'build':
            result = build_scan(latest_scan(state_dir), settings['hidden'], status.progress)
            message = 'Map rebuilt: found {found} of {total} LEDs'.format(**result)
        else:
            status.progress('Putting the new map in place')
            count = apply_map(latest_scan(state_dir))
            message = 'Image mode now uses the new map ({} LEDs)'.format(count)
        status.finish('done', message, result)
    except KeyboardInterrupt:
        status.finish('cancelled', 'Stopped before it finished')
    except MapError as e:
        status.finish('failed', str(e))
        sys.exit(1)
    except SystemExit:
        # li.Arduino exits when it can't open the serial port
        status.finish('failed', "Couldn't open the Arduino on {}".format(li.SERIAL_PORT))
        raise
    except Exception as e:
        status.finish('failed', 'Unexpected error: {}'.format(e))
        raise


# ---------------------------------------------------------------- command line

def print_progress(step, done=0, total=0):
    if total:
        print('\r{} ({} of {})   '.format(step, done, total), end='' if done < total else '\n', flush=True)
    else:
        print(step)


def cli_photo(args):
    check_service_stopped()
    print('Saved', photo(args, print_progress))


def cli_scan(args):
    check_service_stopped()
    started = time.monotonic()
    out = scan(args, print_progress)
    print('Took {:.0f} s. Photos in {}'.format(time.monotonic() - started, out))
    print('Next: venv/bin/python tools/map_leds.py build', out)


def cli_build(args):
    print_build(build(args, print_progress))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)

    def hardware(sub, level):
        sub.add_argument('--camera', default='/dev/video0', help='webcam device (default /dev/video0)')
        sub.add_argument('--exposure', type=float, help="fixed exposure in the camera's own units "
                                                         '(default: automatic)')
        sub.add_argument('--port', default=li.SERIAL_PORT, help='Arduino serial port')
        sub.add_argument('--level', type=int, default=level, choices=range(1, li.MAX_COLOR + 1),
                         metavar='1-{}'.format(li.MAX_COLOR), help='LED brightness (default {})'.format(level))

    sub = commands.add_parser('photo', help='light every LED dim and take one photo, to check the framing')
    hardware(sub, PHOTO_LEVEL)
    sub.add_argument('--out', help='where to save it (default {}/framing.jpg)'.format(SCAN_ROOT))
    sub.set_defaults(run=cli_photo)

    sub = commands.add_parser('scan', help='photograph each LED on its own')
    hardware(sub, LIT_LEVEL)
    sub.add_argument('--leds', type=parse_leds, default=list(range(li.NUM_LEDS)),
                     help='which LEDs, e.g. 0-499 or 3,10-20 (default all)')
    sub.add_argument('--out', help='folder for the photos (default {}/<date>_<time>)'.format(SCAN_ROOT))
    sub.set_defaults(run=cli_scan)

    sub = commands.add_parser('build', help='find the LEDs in a scan and write map.py')
    sub.add_argument('scan', help='the scan folder')
    sub.add_argument('--hidden', choices=('guess', 'dark'), default='guess',
                     help='LEDs the camera missed: guess a position from their neighbours (default), '
                          'or leave them dark in image mode')
    sub.add_argument('--map', help='where to write the map (default map.py in the repo)')
    sub.add_argument('--hide', type=parse_leds, metavar='LEDS', help='LEDs to treat as not seen, e.g. 2-4,11 (found in the wrong place, like a reflection on something white); their position is guessed like any hidden LED')
    sub.add_argument('--ignore', type=parse_box, action='append', metavar='X0,Y0,X1,Y1',
                     help='an area of the photos to ignore, x0,y0,x1,y1 in pixels (a TV or a window that changes during the scan); can be given more than once')
    sub.set_defaults(run=cli_build)

    sub = commands.add_parser('serve', help='light LEDs as told on stdin, for tools/map_remote.py over SSH')
    sub.add_argument('--port', default=li.SERIAL_PORT, help='Arduino serial port')
    sub.add_argument('--stop-lights', action='store_true',
                     help='stop the lights first (sudo -n) and start them again afterwards')
    sub.set_defaults(run=cli_serve)

    sub = commands.add_parser('receive-map', help='put the map.py sent on stdin in place (tools/map_remote.py)')
    sub.add_argument('--restart-lights', action='store_true', help='restart the lights if they are running')
    sub.set_defaults(run=receive_map)

    sub = commands.add_parser('web', help="run a job for the website's Mapping page (see setup/led-mapper@.service)")
    sub.add_argument('job', choices=WEB_JOBS)
    sub.add_argument('--state-dir', default=STATE_DIR, help='default {}'.format(STATE_DIR))
    sub.set_defaults(run=web)

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    try:
        args.run(args)
    except MapError as e:
        sys.exit(str(e))


if __name__ == '__main__':
    main()
