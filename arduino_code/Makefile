# Builds and flashes led_control.ino with Arduino-Makefile from apt.
# Needs: sudo apt-get install gcc-avr avr-libc avrdude arduino-mk arduino-core-avr
# and FastLED 3.7.8 in ~/Arduino/libraries/FastLED:
#   git clone --depth 1 --branch 3.7.8 https://github.com/FastLED/FastLED.git ~/Arduino/libraries/FastLED
#
#   make             build (into build-mega-atmega2560/)
#   make upload      flash it over /dev/ttyACM0 (stop led-strips.service first)

BOARD_TAG     = mega
BOARD_SUB     = atmega2560
ARDUINO_DIR   = /usr/share/arduino
USER_LIB_PATH = $(HOME)/Arduino/libraries
ARDUINO_LIBS  = FastLED
MONITOR_PORT  = /dev/ttyACM0
SIZEFLAGS     = -B    # Debian's avr-size has no -C (Arduino.mk's default)
# Debian's avrdude keeps its config here, not where Arduino.mk looks for it
AVRDUDE_CONF  = /etc/avrdude.conf

include /usr/share/arduino/Arduino.mk
