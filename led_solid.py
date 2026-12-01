#!/usr/bin/env python3
"""Hardware test: fade the whole strip through blue, green and red.

Uses the Arduino's "one colour for every LED" command (0x01, r, g, b).
Stop led_interface.py first, since only one program can use the serial port.
"""

import time

import serial

START_BYTE = 0xFF      # protocol 2: every message starts with this
ACK_BYTE = b'K'        # protocol 2: sent back once the colour is shown

# Current firmware runs at 1,000,000 baud, older firmware at 500,000. Opening the port
# restarts the Arduino, which greets us; at the wrong speed the greeting is garbage.
for baud in (1000000, 500000):
    ser = serial.Serial('/dev/ttyACM0', baud, write_timeout=0, timeout=5, exclusive=True)
    greeting = ser.readline().decode('ascii', errors='replace').strip()
    if greeting == 'Program Started':
        break
    ser.close()
print(greeting, 'at', baud, 'baud')
ser.timeout = 0.5
protocol_2 = ser.readline().decode('ascii', errors='replace').strip() == 'protocol 2'
print('Firmware protocol', 2 if protocol_2 else 1)
time.sleep(1)
print('GO! (Ctrl+C to stop)')


def fill(r, g, b):
    if protocol_2:
        ser.reset_input_buffer()
        ser.write(bytes([START_BYTE, 1, min(r, 254), min(g, 254), min(b, 254)]))
        ser.timeout = 0.25
        if ser.read(1) != ACK_BYTE:
            print('No answer from the Arduino')
    else:
        ser.write(bytes([1, r, g, b]))
        time.sleep(0.016)


i = 0
try:
    while True:
        level = i % 255
        for color in ((0, 0, level), (0, level, 0), (level, 0, 0)):
            fill(*color)
        i += 1
except KeyboardInterrupt:
    fill(0, 0, 0)
finally:
    ser.close()
