#!/bin/bash
# The lights' part of a rebuild (MIGRATION.md steps 2-4): sound card, Python
# packages + venv, and the led-strips service. Safe to run again: anything already
# set up is left alone, and it says what it changed.
#   sudo bash /opt/led_strips/setup/install-lights.sh
# Run it twice on a fresh install: the first run sets config.txt and needs a
# reboot; the second (after the reboot) can then load the sound card's mixer.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
LED="$(dirname "$HERE")"                       # /opt/led_strips
OWNER="$(stat -c %U "$LED")"                   # krakos: the service and venv run as this user
CONFIG_TXT=/boot/firmware/config.txt
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo." >&2; exit 1; }
[ "$OWNER" != root ] || { echo "$LED should belong to the login user, not root." >&2; exit 1; }
reboot_needed=0

echo "== 1/5 Packages =="
apt-get -y -q install alsa-utils python3-venv python3-numpy python3-scipy python3-pil \
    python3-serial python3-websocket python3-pyaudio \
    python3-opencv | tail -1   # opencv: only for the webcam in tools/map_leds.py
for group in dialout audio; do           # the Arduino's serial port, the sound card
    if id -nG "$OWNER" | tr ' ' '\n' | grep -qx "$group"; then
        echo "$OWNER already in $group"
    else
        usermod -aG "$group" "$OWNER"; echo "added $OWNER to $group (log in again to use it by hand)"
    fi
done

echo "== 2/5 config.txt (sound card, no onboard/HDMI audio, no Wi-Fi) =="
changed=0
before_change() {    # keep the original once, before the first edit
    [ "$changed" = 1 ] || cp -n "$CONFIG_TXT" "$CONFIG_TXT.bak"
    changed=1
}
if grep -qx 'dtparam=audio=on' "$CONFIG_TXT"; then
    before_change; sed -i 's/^dtparam=audio=on$/dtparam=audio=off/' "$CONFIG_TXT"
fi
if grep -qx 'dtoverlay=vc4-kms-v3d' "$CONFIG_TXT"; then
    before_change; sed -i 's/^dtoverlay=vc4-kms-v3d$/dtoverlay=vc4-kms-v3d,noaudio/' "$CONFIG_TXT"
fi
for line in dtoverlay=disable-wifi dtoverlay=audioinjector-wm8731-audio; do
    if ! grep -qx "$line" "$CONFIG_TXT"; then
        before_change
        # Add it to the [all] section at the end (add the header if the file ends in another section)
        last_section=$(grep -E '^\[' "$CONFIG_TXT" | tail -1 || true)
        [ -z "$last_section" ] || [ "$last_section" = "[all]" ] || printf '\n[all]\n' >> "$CONFIG_TXT"
        echo "$line" >> "$CONFIG_TXT"
    fi
done
if [ "$changed" = 1 ]; then
    echo "config.txt changed (backup: $CONFIG_TXT.bak); reboot, then run this script again"
    reboot_needed=1
else
    echo "config.txt already set"
fi

echo "== 3/5 Sound card: default device and mixer =="
if cmp -s "$HERE/alsa/asound.conf" /etc/asound.conf; then
    echo "/etc/asound.conf already set"
else
    install -m 644 "$HERE/alsa/asound.conf" /etc/asound.conf; echo "installed /etc/asound.conf"
fi
if ! grep -q audioinjectorpi /proc/asound/cards 2>/dev/null; then
    echo "Audio Injector card not loaded yet; mixer not set (reboot, then run again)"
    reboot_needed=1
elif grep -q 'state.audioinjectorpi' /var/lib/alsa/asound.state 2>/dev/null; then
    # Already saved once: keep it, since it holds any volume set since (from the website)
    echo "mixer already saved (/var/lib/alsa/asound.state); left as it is"
else
    alsactl --file "$HERE/alsa/asound.state.RCA.thru.test" restore audioinjectorpi 2>/dev/null || true
    alsactl store audioinjectorpi
    echo "mixer set to line-in (RCA) and saved; it's restored at every boot"
fi

echo "== 4/5 Python venv =="
if [ -x "$LED/venv/bin/python" ]; then
    echo "venv already there"
else
    sudo -u "$OWNER" python3 -m venv --system-site-packages "$LED/venv"; echo "created $LED/venv"
fi
sudo -u "$OWNER" "$LED/venv/bin/python" -c 'import numpy, scipy, PIL, serial, websocket, pyaudio' \
    && echo "all Python packages import"
if [ -f "$LED/config.json" ]; then
    echo "config.json already there"
else
    sudo -u "$OWNER" cp "$LED/config.example.json" "$LED/config.json"
    echo "created config.json from config.example.json"
fi
[ -f "$LED/network.cfg" ] || echo "NOTE: copy network.cfg (Pixelblaze addresses) into $LED; it isn't in git"

echo "== 5/5 led-strips service =="
unit=/etc/systemd/system/led-strips.service
if cmp -s "$HERE/led-strips.service" "$unit"; then
    echo "service file already installed"
else
    install -m 644 "$HERE/led-strips.service" "$unit"
    systemctl daemon-reload
    echo "installed $unit"
    if systemctl is-active -q led-strips; then systemctl restart led-strips; echo "restarted it"; fi
fi
if systemctl is-enabled -q led-strips; then
    echo "service already starts at boot"
else
    systemctl enable -q led-strips; echo "service now starts at boot"
fi
if [ "$reboot_needed" = 1 ]; then
    echo "Not starting it yet: reboot first."
elif systemctl is-active -q led-strips; then
    echo "service running"
else
    systemctl start led-strips; echo "service started"
fi
