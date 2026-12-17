// LED strip firmware for the Arduino Mega: receives colours from the Pi over USB
// serial and shows them on 348 WS2812B LEDs with FastLED.
//
// Protocol 2 (Nov 2026). Every message starts with START_BYTE, then a command byte:
//   0xFF 0x00 <NUM_LEDS x r,g,b>   one colour per LED
//   0xFF 0x01 <r> <g> <b>     every LED the same colour
//   0xFF 0x02                 the built-in Christmas palette
// Colour values must be 0-254: 0xFF only ever means "a message starts here".
// After each message is shown, the Arduino sends ACK_BYTE. The Pi waits for it before
// sending the next message, because FastLED.show() turns interrupts off for ~15 ms
// and any byte arriving then is lost.
//
// If a byte is lost anyway, that message never completes; the next START_BYTE
// abandons it and starts again, so the strip is out of step for one frame at most.
// (Protocol 1 only counted bytes, so one lost byte shifted every frame after it
// until the Pi restarted.)
//
// At startup it prints "Program Started" and "protocol 2" on separate lines, which
// led_interface.py reads to tell this firmware from the old one.

#include <FastLED.h>

#define LED_PIN       8
#define NUM_LEDS      348   // must match NUM_LEDS in led_interface.py
                            // (the strip on the tree ends at LED 347, Dec 2026)
#define LED_TYPE      WS2812B
#define COLOR_ORDER   GRB
#define BRIGHTNESS    255

#define START_BYTE    0xFF
#define ACK_BYTE      'K'
#define CMD_FRAME     0x00
#define CMD_FILL      0x01
#define CMD_PALETTE   0x02

CRGB leds[NUM_LEDS];
CRGBPalette16 currentPalette;
extern const TProgmemPalette16 ChristmasPalette_p PROGMEM;
uint8_t startIndex = 0;

enum State { WAIT_START, WAIT_COMMAND, READ_PAYLOAD };
State state = WAIT_START;
uint8_t command;
uint16_t payloadPos;
uint16_t payloadLength;
uint8_t fillColor[3];


void fillLEDs(uint8_t r, uint8_t g, uint8_t b) {
  for (int i = 0; i < NUM_LEDS; i++) {
    leds[i].setRGB(r, g, b);
  }
}


void fillLEDsWithChristmas() {   // alternating red and green
  for (int i = 0; i < NUM_LEDS; i++) {
    if (i % 2 == 0) leds[i].setRGB(55, 0, 0);
    else            leds[i].setRGB(0, 55, 0);
  }
}


void fillLEDsFromPalette(uint8_t colorIndex) {
  for (int i = 0; i < NUM_LEDS; i++) {
    leds[i] = ColorFromPalette(currentPalette, colorIndex, 255, LINEARBLEND);
    colorIndex += 3;
  }
}


void showAndAck() {
  FastLED.show();
  Serial.write(ACK_BYTE);
  state = WAIT_START;
}


void startCommand(uint8_t cmd) {
  command = cmd;
  payloadPos = 0;
  if (cmd == CMD_FRAME) {
    payloadLength = NUM_LEDS * 3;
    state = READ_PAYLOAD;
  } else if (cmd == CMD_FILL) {
    payloadLength = 3;
    state = READ_PAYLOAD;
  } else if (cmd == CMD_PALETTE) {
    fillLEDsFromPalette(startIndex);
    showAndAck();
  } else {
    state = WAIT_START;   // unknown command: ignore until the next START_BYTE
  }
}


void readPayloadByte(uint8_t b) {
  if (command == CMD_FRAME) {
    // CRGB is stored as r, g, b, the same order the Pi sends.
    ((uint8_t *)leds)[payloadPos] = b;
  } else {
    fillColor[payloadPos] = b;
  }
  payloadPos++;
  if (payloadPos == payloadLength) {
    if (command == CMD_FILL) {
      fillLEDs(fillColor[0], fillColor[1], fillColor[2]);
    }
    showAndAck();
  }
}


void setup() {
  delay(500);   // power-up safety delay
  FastLED.addLeds<LED_TYPE, LED_PIN, COLOR_ORDER>(leds, NUM_LEDS).setCorrection(TypicalLEDStrip);
  FastLED.setBrightness(BRIGHTNESS);
  currentPalette = ChristmasPalette_p;

  // Faster doesn't help: the Mega's USB chip delivers only ~52 kB/s whatever the
  // baud rate (measured Dec 2026), so a frame takes ~29 ms to arrive at any speed.
  Serial.begin(500000);

  // Startup flash to show it booted
  fillLEDs(0, 0, 0);
  FastLED.show();
  delay(200);
  fillLEDsWithChristmas();
  FastLED.show();
  delay(200);
  fillLEDs(0, 0, 0);
  FastLED.show();

  // Anything the Pi sent while we were busy above is partial; start clean.
  while (Serial.available() > 0) Serial.read();

  Serial.println("Program Started");
  Serial.println("protocol 2");
}


void loop() {
  startIndex++;
  while (Serial.available() > 0) {
    uint8_t b = Serial.read();
    if (b == START_BYTE) {          // always the start of a new message
      state = WAIT_COMMAND;
      continue;
    }
    switch (state) {
      case WAIT_START:   break;     // out of step: skip until the next START_BYTE
      case WAIT_COMMAND: startCommand(b); break;
      case READ_PAYLOAD: readPayloadByte(b); break;
    }
  }
}


// The palette for command 0x02, stored in flash.
const TProgmemPalette16 ChristmasPalette_p PROGMEM =
{
    CRGB::White,
    CRGB::Red,
    CRGB::Red,
    CRGB::Red,
    CRGB::Red,
    CRGB::Red,
    CRGB::Red,
    CRGB::White,

    CRGB::Green,
    CRGB::Green,
    CRGB::Green,
    CRGB::Green,
    CRGB::Green,
    CRGB::Green,
    CRGB::White,
    // 16th entry left out, as in the original (black)
};
