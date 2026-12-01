"""Runs led_interface.run() end to end with a fake Arduino and fake audio."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import serial

from support import REPO, StopRun, fake_pyaudio, fake_serial_class
import led_interface as li

FRAMES = 40


def run_lights(config_changes, silent=False, protocol=2):
    """Run the main loop for FRAMES frames in a scratch copy of the repo files."""
    work = tempfile.mkdtemp()
    try:
        shutil.copy(os.path.join(REPO, 'config.example.json'), os.path.join(work, 'config.json'))
        shutil.copy(os.path.join(REPO, 'colorsettings.txt'), work)
        shutil.copytree(os.path.join(REPO, 'images'), os.path.join(work, 'images'))
        config_path = os.path.join(work, 'config.json')
        with open(config_path) as fd:
            config = json.load(fd)
        config.update(config_changes)
        with open(config_path, 'w') as fd:
            json.dump(config, fd)

        writes, open_kwargs = [], []
        pyaudio = fake_pyaudio(silent)
        old_cwd = os.getcwd()
        os.chdir(work)
        try:
            with mock.patch.dict(sys.modules, {'pyaudio': pyaudio}), \
                    mock.patch.object(li.serial, 'Serial', fake_serial_class(FRAMES, writes, open_kwargs, protocol)), \
                    _quiet():
                try:
                    li.run()
                except StopRun:
                    pass
        finally:
            os.chdir(old_cwd)
        with open(os.path.join(work, 'status.log')) as fd:
            status = fd.read()
        return writes, open_kwargs, pyaudio.opened, status
    finally:
        shutil.rmtree(work, ignore_errors=True)


class _quiet:
    """Silence led_interface's log output while the main loop runs."""

    def __enter__(self):
        li.logging.disable(li.logging.CRITICAL)

    def __exit__(self, *exc):
        li.logging.disable(li.logging.NOTSET)


class MainLoopTest(unittest.TestCase):

    SCENARIOS = [
        ('music', {'mode': 'music'}, False),
        ('silence', {'mode': 'music'}, True),
        ('pulse with runners', {'mode': 'pulse', 'use_runners': True}, False),
        ('GIF with runners', {'mode': 'static', 'load_image': True, 'image_path': './images/swirl.gif',
                              'use_runners': True, 'shimmer': False}, False),
        ('PNG in music mode', {'mode': 'music', 'load_image': True, 'image_path': './images/kyle.png'}, False),
    ]

    def test_scenarios(self):
        for name, changes, silent in self.SCENARIOS:
            with self.subTest(name):
                writes, open_kwargs, opened, status = run_lights(changes, silent)

                # Serial port: right settings, opened exclusively.
                self.assertEqual(open_kwargs[0]['port'], '/dev/ttyACM0')
                self.assertEqual(open_kwargs[0]['baud'], 1000000)
                self.assertIs(open_kwargs[0]['exclusive'], True)
                # Audio: 2 channels of float32 at 32 kHz, passed through to the output.
                self.assertEqual((opened[0]['format'], opened[0]['channels'], opened[0]['rate'],
                                  opened[0]['input'], opened[0]['output']),
                                 ('paFloat32', 2, 32000, True, True))

                # Protocol 2: no resync burst; every frame is the start byte, the
                # command byte and 1500 colour bytes, none of which is the start byte.
                frames = writes[:FRAMES]
                self.assertEqual(len(frames), FRAMES)
                for _, data in frames:
                    self.assertEqual(len(data), 2 + li.NUM_SUBPIXELS)
                    self.assertEqual(data[:2], bytes([li.START_BYTE, li.FRAME_COMMAND]))
                    self.assertNotIn(li.START_BYTE, data[2:])

                # status.log: "<pid>\n<time>\n".
                pid, stamp, rest = status.split('\n')
                self.assertEqual((pid, rest), (str(os.getpid()), ''))
                self.assertLess(abs(int(stamp) - time.time()), 5)


    def test_old_firmware_gets_protocol_1(self):
        writes, open_kwargs, _, _ = run_lights({'mode': 'music'}, protocol=1)
        # Tried the new speed first, got garbage, then the old speed.
        self.assertEqual([k['baud'] for k in open_kwargs], [1000000, 500000])
        # Starts with the resync burst, then waits for it to settle.
        self.assertEqual(writes[0][1], bytes([li.RESYNC_BYTE]) * li.FRAME_LENGTH)
        self.assertGreaterEqual(writes[1][0] - writes[0][0], li.RESYNC_SETTLE - 0.002)
        # Every frame is the command byte plus 1500 colour bytes, SHOW_GAP apart.
        frames = writes[1:FRAMES + 1]
        self.assertEqual(len(frames), FRAMES)
        for _, data in frames:
            self.assertEqual(len(data), li.FRAME_LENGTH)
            self.assertEqual(data[0], li.FRAME_COMMAND)
        gaps = [b[0] - a[0] for a, b in zip(frames, frames[1:])]
        self.assertGreaterEqual(min(gaps), li.SHOW_GAP - 0.001)


class ScriptedSerial:
    """A serial port whose greeting and answers are given by the test."""

    def __init__(self, lines, answers, log):
        self.lines, self.answers, self.log = list(lines), list(answers), log
        self.timeout = None
        self.pending = b''

    def readline(self):
        return self.lines.pop(0) if self.lines else b''

    def write(self, data):
        self.log.append(('write', bytes(data[:2])))
        answer = self.answers.pop(0) if self.answers else b'K'
        if isinstance(answer, Exception):
            raise answer
        self.pending += answer
        return len(data)

    def read(self, size=1):
        self.log.append(('read',))
        got, self.pending = self.pending[:size], self.pending[size:]
        return got

    @property
    def in_waiting(self):
        return len(self.pending)

    def reset_input_buffer(self):
        self.pending = b''

    def reset_output_buffer(self):
        self.log.append(('reset',))

    def flush(self):
        pass

    def close(self):
        pass


def scripted(lines, answers, log):
    return lambda *args, **kwargs: ScriptedSerial(lines, answers, log)


PROTOCOL_2 = [b'Program Started\r\n', b'protocol 2\r\n']


class ArduinoProtocol2Test(unittest.TestCase):

    def test_detects_firmware(self):
        for lines, answers, expected in [
                (PROTOCOL_2, [], 2),
                ([b'Program Started\r\n', b'1501\r\n'], [], 1),
                ([], [b'K'], 2),            # no greeting, but it answers the palette probe
                ([], [b''], 1)]:            # no greeting and no answer
            with self.subTest(lines=lines, answers=answers):
                with mock.patch.object(li.serial, 'Serial', scripted(lines, answers, [])), \
                        self.assertLogs('led_strips', 'INFO'):
                    self.assertEqual(li.Arduino().protocol, expected)

    def test_waits_for_the_answer_before_each_frame(self):
        log = []
        with mock.patch.object(li.serial, 'Serial', scripted(PROTOCOL_2, [], log)), \
                self.assertLogs('led_strips', 'INFO'):
            arduino = li.Arduino()
            arduino.resync()        # nothing to do in protocol 2
            for _ in range(3):
                arduino.send(bytes(li.NUM_SUBPIXELS))
        frame = ('write', bytes([li.START_BYTE, li.FRAME_COMMAND]))
        self.assertEqual(log, [frame, ('read',), frame, ('read',), frame])

    def test_missed_answer_is_reported_once_a_minute_and_sending_goes_on(self):
        log = []
        with mock.patch.object(li.serial, 'Serial', scripted(PROTOCOL_2, [b'', b'', b'K', b''], log)):
            with self.assertLogs('led_strips', 'WARNING') as logs:
                arduino = li.Arduino()
                for _ in range(5):
                    arduino.send(bytes(li.NUM_SUBPIXELS))
        warnings = [r.getMessage() for r in logs.records if r.levelname == 'WARNING']
        self.assertEqual(len(warnings), 1)
        self.assertIn('1 frame(s) not acknowledged', warnings[0])
        self.assertEqual(log.count(('write', bytes([li.START_BYTE, li.FRAME_COMMAND]))), 5)

    def test_unexpected_text_is_reported(self):
        with mock.patch.object(li.serial, 'Serial', scripted(PROTOCOL_2, [b'Program Started\r\n'], [])):
            with self.assertLogs('led_strips', 'WARNING') as logs:
                arduino = li.Arduino()
                arduino.send(bytes(li.NUM_SUBPIXELS))
                arduino.send(bytes(li.NUM_SUBPIXELS))
        self.assertIn('did it restart', logs.output[-1])

    def test_write_timeout_drops_the_frame_without_waiting(self):
        log = []
        answers = [serial.SerialTimeoutException('Write timeout')]
        with mock.patch.object(li.serial, 'Serial', scripted(PROTOCOL_2, answers, log)), \
                self.assertLogs('led_strips', 'WARNING'):
            arduino = li.Arduino()
            arduino.send(bytes(li.NUM_SUBPIXELS))
            arduino.send(bytes(li.NUM_SUBPIXELS))
        frame = ('write', bytes([li.START_BYTE, li.FRAME_COMMAND]))
        self.assertEqual(log, [frame, ('reset',), frame])


class ArduinoTest(unittest.TestCase):

    def test_write_timeout_clears_output_and_resyncs(self):
        log = []

        class TimeoutSerial:
            def __init__(self, *args, **kwargs):
                self.fail = True

            lines = [b'Program Started\r\n', b'1501\r\n']

            def readline(self):
                return self.lines.pop(0) if self.lines else b''

            def write(self, data):
                log.append(('write', len(data), data[0]))
                if self.fail and data[0] == li.FRAME_COMMAND:
                    self.fail = False
                    raise serial.SerialTimeoutException('Write timeout')
                return len(data)

            def flush(self):
                log.append(('flush',))

            def reset_output_buffer(self):
                log.append(('reset',))

        with mock.patch.object(li.serial, 'Serial', TimeoutSerial), self.assertLogs('led_strips', 'INFO'):
            arduino = li.Arduino()
            arduino.send(bytes(li.NUM_SUBPIXELS))
            arduino.send(bytes(li.NUM_SUBPIXELS))
        self.assertEqual(log, [('write', 1501, 0), ('reset',), ('write', 1501, li.RESYNC_BYTE), ('flush',),
                               ('write', 1501, 0), ('flush',)])

    def test_second_copy_exits_if_port_is_busy(self):
        def busy(*args, **kwargs):
            raise serial.SerialException('Could not exclusively lock port /dev/ttyACM0')

        with mock.patch.object(li.serial, 'Serial', busy), self.assertLogs('led_strips', 'ERROR'):
            with self.assertRaises(SystemExit) as raised:
                li.Arduino()
        self.assertEqual(raised.exception.code, 1)


if __name__ == '__main__':
    unittest.main()
