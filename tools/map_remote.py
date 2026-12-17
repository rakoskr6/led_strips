#!/usr/bin/env python3
"""Map the LEDs with this computer's webcam (a laptop or a Surface) instead of one on the Pi.

This computer takes the photos and finds the LEDs; the Pi only lights them, one
at a time, as told over a single SSH connection (`map_leds.py serve` on the Pi).
The finished map.py is sent back over SSH (`map_leds.py receive-map`).

Needs: SSH to the Pi with a key (on Windows it uses WSL's ssh if WSL is installed:
`wsl ssh krakos@192.168.1.219` should work without a password), the Pi on the
same branch as this checkout, and on this computer
    python -m venv venv
    venv\\Scripts\\pip install numpy scipy pillow pyserial websocket-client opencv-python

Steps, with the computer propped up where it sees the whole tree and won't move:

1. Which camera? Saves a photo from each one it finds (no Pi needed):
       venv\\Scripts\\python tools\\map_remote.py cameras

2. Check the framing. Lights every LED dim on the Pi and takes one photo:
       venv\\Scripts\\python tools\\map_remote.py photo --camera 1

3. Scan (a few minutes; the lights stop meanwhile and start again after),
   then find the LEDs in the photos, here:
       venv\\Scripts\\python tools\\map_remote.py scan --camera 1

4. Look at map_preview.jpg in the scan folder, then send the map to the Pi
   (it restarts the lights so image mode uses it):
       venv\\Scripts\\python tools\\map_remote.py push ~/led_map/<scan>

`build <scan>` finds the LEDs again with other settings (`--hidden dark`) without
re-scanning. The Pi's firewall allows only 4 new SSH connections a minute, and
each command here uses one.
"""

import argparse
import logging
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time

import numpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import map_leds  # noqa: E402
from map_leds import MapError, li  # noqa: E402

DEFAULT_PI = os.environ.get('LED_PI', 'krakos@pi.local')
# Which ssh: "wsl" runs the one in the Windows Subsystem for Linux (with its keys and
# known_hosts); "ssh" the one on the PATH. "auto": wsl on Windows if it's installed.
DEFAULT_SSH = os.environ.get('LED_SSH', 'auto')
PI_DIR = '/opt/led_strips'
SETTLE = 0.3          # seconds of frames thrown away after each change (Windows queues a few)
CAMERAS_TO_TRY = 4


def pi_command(pi_dir, *args):
    """The shell command that runs map_leds.py on the Pi."""
    return 'cd {} && exec venv/bin/python tools/map_leds.py {}'.format(
        shlex.quote(pi_dir), ' '.join(shlex.quote(a) for a in args))


def ssh(host, command, via='ssh'):
    """The ssh command line: no terminal, and give up on a dead connection within ~30 s.

    via='wsl' runs WSL's ssh. WSL 1 can't look up .local names, so the name is looked up
    here on the Windows side and WSL's ssh is given the address.
    """
    if via == 'auto':
        via = 'wsl' if sys.platform == 'win32' and shutil.which('wsl') else 'ssh'
    prefix = ['ssh']
    if via == 'wsl':
        prefix = ['wsl', '-e', 'ssh']      # -e: no shell in between, so the command arrives as is
        user, at, name = host.rpartition('@')
        if name.endswith('.local'):
            try:
                host = user + at + socket.gethostbyname(name)
            except OSError:
                pass                       # let ssh say it can't find it
    return prefix + ['-T', '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3', host, command]


class RemoteStrip(map_leds.Strip):
    """Lights the LEDs on the Pi through `map_leds.py serve`, over one SSH connection.

    command: what to run (the ssh command line; tests run a local stand-in instead).
    The Pi's messages (its log, SSH errors) go straight to this console.
    """

    def __init__(self, command):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, bufsize=1)
        try:
            hello = self._answer()
        except MapError:
            self._end()
            raise
        parts = hello.split()
        if parts[:1] != ['ready'] or len(parts) != 3:
            self._end()
            raise MapError('Unexpected answer from the Pi: {!r}'.format(hello))
        if int(parts[1]) != li.NUM_LEDS:
            self.close()
            raise MapError('The Pi has {} LEDs but this checkout has {}. Put both on the same branch.'.format(
                parts[1], li.NUM_LEDS))

    def _answer(self):
        line = self.process.stdout.readline()
        if not line:
            self._end()
            raise MapError('The Pi closed the connection (its messages, if any, are above)')
        line = line.strip()
        if line.startswith('error '):
            raise MapError('The Pi says: ' + line[6:])
        return line

    def show(self, levels):
        levels = numpy.asarray(levels, dtype=numpy.uint8)
        try:
            self.process.stdin.write('show {}\n'.format(levels.tobytes().hex()))
            self.process.stdin.flush()
        except OSError:
            self._end()
            raise MapError('The connection to the Pi dropped')
        if self._answer() != 'ok':
            raise MapError('Unexpected answer from the Pi')

    def close(self):
        """LEDs off, and the Pi lets the Arduino go (and restarts the lights if it stopped them)."""
        if self.process.poll() is None:
            try:
                self.process.stdin.write('quit\n')
                self.process.stdin.flush()
            except OSError:
                pass
        self._end()

    def _end(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


def remote_hardware(args):
    """A hardware opener for map_leds.photo/scan: the webcam here, the LEDs on the Pi."""
    def open_remote(_, progress):
        progress('Starting the webcam')
        camera = map_leds.Camera(args.camera, args.exposure, settle=args.settle, rotate=args.rotate)
        try:
            progress('Connecting to the Pi ({})'.format(args.pi))
            command = ssh(args.pi, pi_command(args.pi_dir, 'serve', '--stop-lights'), args.ssh)
            return RemoteStrip(command), camera
        except BaseException:
            camera.close()
            raise
    return open_remote


def show_file(path):
    if hasattr(os, 'startfile'):
        os.startfile(path)      # opens it in the Photos app on Windows


def cmd_cameras(args):
    os.makedirs(map_leds.SCAN_ROOT, exist_ok=True)
    found = 0
    for index in range(CAMERAS_TO_TRY):
        try:
            camera = map_leds.Camera(str(index), args.exposure, settle=args.settle, rotate=args.rotate)
        except MapError:
            continue
        try:
            path = os.path.join(map_leds.SCAN_ROOT, 'camera_{}.jpg'.format(index))
            image = camera.take()
            image.save(path, quality=90)
            black = max(image.convert('L').getextrema()) < 10
            print('Camera {}: {}{}'.format(index, path, '  (all black: is its lens covered?)' if black else ''))
            found += 1
        finally:
            camera.close()
    if not found:
        raise MapError('No camera found')
    print('Use the one that sees the tree, e.g. --camera 1 (often the one on the back).')


def cmd_photo(args):
    args.out = args.out or os.path.join(map_leds.SCAN_ROOT, 'framing.jpg')
    path = map_leds.photo(args, map_leds.print_progress, remote_hardware(args))
    print('Saved', path)
    show_file(path)


def cmd_scan(args):
    started = time.monotonic()
    args.source = 'remote'
    out = map_leds.scan(args, map_leds.print_progress, remote_hardware(args))
    print('Took {:.0f} s. Photos in {}'.format(time.monotonic() - started, out))
    build_here(out, args.hidden, args.ignore, args.hide)


def build_here(scan_dir, hidden, ignore=None, hide=None):
    """Find the LEDs and write map.py into the scan folder (not this checkout's map.py)."""
    summary = map_leds.build(argparse.Namespace(scan=scan_dir, hidden=hidden, ignore=ignore, hide=hide,
                                                map=os.path.join(scan_dir, 'map.py')),
                             map_leds.print_progress)
    map_leds.print_build(summary)
    print('Check the preview, then send it to the Pi with:')
    print('    python tools/map_remote.py push "{}"'.format(scan_dir))
    show_file(summary['preview'])


def cmd_build(args):
    build_here(args.scan, args.hidden, args.ignore, args.hide)


def cmd_push(args):
    source = os.path.join(args.scan, 'map.py')
    if not os.path.exists(source):
        raise MapError('No map.py in {}. Build it first.'.format(args.scan))
    with open(source, 'rb') as fd:
        data = fd.read().replace(b'\r\n', b'\n')     # written on Windows; the Pi's copy is Unix-style
    command = ssh(args.pi, pi_command(args.pi_dir, 'receive-map', '--restart-lights'), args.ssh)
    result = subprocess.run(command, input=data)
    if result.returncode:
        raise MapError("The Pi didn't take the map (its messages are above)")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)

    def pi(sub):
        sub.add_argument('--pi', default=DEFAULT_PI,
                         help='user@host for SSH (default {}; or set LED_PI)'.format(DEFAULT_PI))
        sub.add_argument('--pi-dir', default=PI_DIR, help='the checkout on the Pi (default {})'.format(PI_DIR))
        sub.add_argument('--ssh', choices=('auto', 'wsl', 'ssh'), default=DEFAULT_SSH,
                         help="wsl: WSL's ssh and keys; ssh: the one on the PATH; auto (default): wsl on "
                              'Windows if installed. Or set LED_SSH')

    def camera(sub, level=None):
        sub.add_argument('--camera', default='0', help='which webcam: 0, 1, ... (see `cameras`; default 0)')
        sub.add_argument('--exposure', type=float,
                         help='fixed exposure (Windows: log2 of seconds, e.g. -6; default automatic)')
        sub.add_argument('--settle', type=float, default=SETTLE,
                         help='seconds to wait for a fresh frame after each change (default {})'.format(SETTLE))
        sub.add_argument('--rotate', type=int, choices=(0, 90, 180, 270), default=0,
                         help='turn the photos this many degrees anticlockwise, if the camera is held '
                              'sideways or upside down (default 0)')
        if level is not None:
            sub.add_argument('--level', type=int, default=level, choices=range(1, li.MAX_COLOR + 1),
                             metavar='1-{}'.format(li.MAX_COLOR), help='LED brightness (default {})'.format(level))

    def hidden(sub):
        sub.add_argument('--hide', type=map_leds.parse_leds, metavar='LEDS', help='LEDs to treat as not seen, e.g. 2-4,11 (found in the wrong place, like a reflection on something white); their position is guessed like any hidden LED')
        sub.add_argument('--ignore', type=map_leds.parse_box, action='append', metavar='X0,Y0,X1,Y1',
                         help='an area of the photos to ignore, x0,y0,x1,y1 in pixels (a TV or a window that changes during the scan); can be given more than once (drawn yellow in the preview)')
        sub.add_argument('--hidden', choices=('guess', 'dark'), default='guess',
                         help="LEDs the camera can't see: guess a position from their neighbours (default), "
                              'or leave them dark in image mode')

    sub = commands.add_parser('cameras', help='save a photo from each webcam, to pick one (no Pi needed)')
    camera(sub)
    sub.set_defaults(run=cmd_cameras)

    sub = commands.add_parser('photo', help='light every LED dim and take one photo, to check the framing')
    pi(sub)
    camera(sub, map_leds.PHOTO_LEVEL)
    sub.add_argument('--out', help='where to save it (default {})'.format(
        os.path.join(map_leds.SCAN_ROOT, 'framing.jpg')))
    sub.set_defaults(run=cmd_photo)

    sub = commands.add_parser('scan', help='photograph each LED on its own, then find them')
    pi(sub)
    camera(sub, map_leds.LIT_LEVEL)
    hidden(sub)
    sub.add_argument('--leds', type=map_leds.parse_leds, default=list(range(li.NUM_LEDS)),
                     help='which LEDs, e.g. 0-499 or 3,10-20 (default all)')
    sub.add_argument('--out', help='folder for the photos (default {})'.format(
        os.path.join(map_leds.SCAN_ROOT, '<date>_<time>')))
    sub.set_defaults(run=cmd_scan)

    sub = commands.add_parser('build', help='find the LEDs in a scan again (writes map.py in the scan folder)')
    sub.add_argument('scan', help='the scan folder')
    hidden(sub)
    sub.set_defaults(run=cmd_build)

    sub = commands.add_parser('push', help="send a scan's map.py to the Pi and restart the lights")
    sub.add_argument('scan', help='the scan folder')
    pi(sub)
    sub.set_defaults(run=cmd_push)

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    try:
        args.run(args)
    except MapError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        sys.exit('Stopped')


if __name__ == '__main__':
    main()
