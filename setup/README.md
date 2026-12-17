# setup/

Files for setting up the Raspberry Pi that runs the lights (Raspberry Pi OS 13 "Trixie"
Lite, repo at `/opt/led_strips`). **To rebuild from a blank SD card, follow
[REBUILD.md](REBUILD.md).** This page explains what each piece is and how to use it day to
day; [MIGRATION.md](../MIGRATION.md) records why things are the way they are.

| File | Installed to | What it is |
|---|---|---|
| [led-strips.service](led-strips.service) | `/etc/systemd/system/led-strips.service` | Runs the lights at boot (see below) |
| [base-system.sh](base-system.sh) | run once with `sudo` | Updates, SSH keys only, firewall |
| [REBUILD.md](REBUILD.md) | | Step-by-step rebuild from a blank SD card |
| [install-lights.sh](install-lights.sh) | run with `sudo` (twice on a new Pi) | Sound card (`config.txt`, mixer), Python venv, `config.json` from the example, the lights service |
| [install-website.sh](install-website.sh) | run once with `sudo` | Apache + PHP and the website's access (see below) |
| [apache/led-site.conf](apache/led-site.conf) | `/etc/apache2/sites-available/led-site.conf` | The website: folder, what's hidden, logs |
| [apache/zz-led-site.conf](apache/zz-led-site.conf) | `/etc/apache2/conf-available/zz-led-site.conf` | Hides the Apache version |
| [apache/php-led-site.ini](apache/php-led-site.ini) | `/etc/php/8.4/apache2/conf.d/99-led-site.ini` | Hides the PHP version; safer session cookie |
| [sudoers-led-strips](sudoers-led-strips) | `/etc/sudoers.d/led-strips` | Lets the website start/stop the lights service, nothing else |
| [ddns/](ddns/) | `/etc/systemd/system/namecheap-ddns.{service,timer}` | Keeps the SSH DNS name pointing at the home IP (see below) |
| [sshd-10-local.conf](sshd-10-local.conf) | `/etc/ssh/sshd_config.d/10-local.conf` | SSH: keys only, no root login |
| [nftables.conf](nftables.conf) | `/etc/nftables.conf` | Firewall: SSH and HTTP from the home network only |
| [alsa/asound.conf](alsa/asound.conf) | `/etc/asound.conf` | Makes the Audio Injector card the default sound device |
| [alsa/asound.state.RCA.thru.test](alsa/asound.state.RCA.thru.test) | loaded with `alsactl` | Mixer settings for line-in (RCA) |
| [alsa/asound.state.MIC.thru.test](alsa/asound.state.MIC.thru.test) | loaded with `alsactl` | Mixer settings for the microphone input (not used) |

## The lights service (systemd)

### What it is

**systemd** is the part of Linux that starts everything at boot (SSH, the network,
the firewall) and keeps it running. Each thing it runs is a **service**, described by a
short text file called a *unit*. [led-strips.service](led-strips.service) is the unit for
the lights. It tells systemd to:

- run `venv/bin/python led_interface.py` in `/opt/led_strips`, as the `krakos` user (not root);
- start it at every boot, after the sound card's mixer settings are restored and the network is up;
- start it again 5 seconds after it crashes or exits with an error (for example when the
  Arduino is unplugged), and never give up;
- leave it stopped if someone stops it on purpose (`systemctl stop`);
- keep it out of home folders and stop it from changing system files.

Before this, a cron `@reboot` line started the lights and nothing restarted them after a
crash. The website started and stopped them by running scripts and `kill`. Once step 5 of
the migration is done, it uses `systemctl` instead.

Everything the program prints goes to the system log (the **journal**), not to a screen
or a file.

### Everyday commands

| To | Run |
|---|---|
| See if it's running, plus its last few log lines | `systemctl status led-strips` |
| Stop it | `sudo systemctl stop led-strips` |
| Start it | `sudo systemctl start led-strips` |
| Restart it (after changing the Python code or `network.cfg`) | `sudo systemctl restart led-strips` |
| Watch the log live | `journalctl -u led-strips -f` (Ctrl+C to quit) |
| Log since the last boot | `journalctl -u led-strips -b` |
| Log for the last hour | `journalctl -u led-strips --since "1 hour ago"` |
| Don't start it at boot any more | `sudo systemctl disable led-strips` |
| Start it at boot again | `sudo systemctl enable led-strips` |

`config.json` is re-read while the program runs, so changing settings (from the website
or with `set_config.py`) doesn't need a restart.

### Running things by hand

Only one program at a time can use the Arduino's serial port. To run `led_solid.py`, or
`led_interface.py` in a terminal to see its output directly, stop the service first:

```bash
sudo systemctl stop led-strips
cd /opt/led_strips && venv/bin/python led_solid.py     # Ctrl+C to quit
sudo systemctl start led-strips
```

If you forget, the second copy exits straight away with
`Could not exclusively lock port /dev/ttyACM0`.

### Installing or changing the unit

The copy systemd uses is the one in `/etc/systemd/system/`, not the one in the repo.
After editing [led-strips.service](led-strips.service), install it again:

```bash
sudo cp /opt/led_strips/setup/led-strips.service /etc/systemd/system/
sudo systemctl daemon-reload            # tell systemd the file changed
sudo systemctl enable --now led-strips  # start at boot, and start now
sudo systemctl restart led-strips       # if it was already running
```

`systemd-analyze verify setup/led-strips.service` checks the file for mistakes first.

### When something's wrong

- **Lights off, service "active (running)":** the program is up but something it talks to
  isn't. Look at `journalctl -u led-strips -b` for Pixelblaze timeouts, serial write
  timeouts, "not acknowledged by the Arduino" or "Waiting for audio" (no sound on line-in).
- **Wrong or shifted colours on the Arduino strips:** check the log says
  "Arduino firmware uses protocol 2". If it says 1, the Arduino has the old firmware back
  (see [The Arduino firmware](#the-arduino-firmware)).
- **Service "activating (auto-restart)" over and over:** the program keeps crashing.
  The journal shows why. An unplugged Arduino looks like this, and it recovers by itself
  once the Arduino is back.
- **Service "inactive (dead)":** someone stopped it, or it isn't enabled. Run
  `sudo systemctl start led-strips`, and `systemctl is-enabled led-strips` to check boot.

## Music mode: how the lights follow the bass

In music mode the brightness comes from the kick drum and bass on the line-in
(`BassAnalyzer` in `led_interface.py`):

1. Both channels are mixed and filtered to 40–120 Hz (the kick drum's thump). The filter runs
   continuously, so a held bass note reads steady instead of flickering.
2. **Level:** the bass's loudness jumps up at once and fades over `release_s`, compared with
   the loudest of the last `decay_len` frames. It gives a glow of up to `level_weight`.
3. **Kick:** a sharp jump in the bass (to `kick_sensitivity` times its lowest point of the last
   ~50 ms) is a kick: a flash that fades over `kick_decay_s`. The flash is as bright as the kick
   is big next to the loudest bass of the last `decay_len` frames (80% of it or more is a full
   flash), so small bumps in quiet passages don't strobe the tree.
   **How much the bass drives the music** overrides that: the kick band's share of the whole
   sound over the last second. At 0.5 or more (bass-driven music) every kick flashes fully; at
   0.15 or less (a quiet intro, a ballad) kicks only flash dimly and the bass glow carries it;
   in between, a blend. Measured Dec 2026: a bass-heavy song 0.7–0.8, a quiet intro 0.03–0.12.
   These are constants (`BASS_SHARE_*`, `QUIET_FLASH`); `bass_meter.py` prints a recording's.
4. The brighter of the two is shaped by `gamma` (higher = darker in between, punchier
   beats) and lifted by `min_brightness`.
5. **Silence:** when the whole line-in (not just the bass) stays below `silence_level` for
   `silence_s` seconds, e.g. the music is paused, the tree fades over a second to the normal
   pattern-mode brightness (`amplitude`). The first sound after that takes it straight back to
   following the music. Quiet music without bass is not silence: it stays in music mode.

Every audio buffer is analysed (not just the latest), in 16 ms buffers, so the lights trail the
music by roughly 50 ms.

| Setting | Default | Turn it… |
|---|---|---|
| `kick_sensitivity` | 1.6 | down (1.3) if kicks are missed, up (2.0) if bass notes flash too |
| `kick_decay_s` | 0.15 | up for longer flashes, down for sharper ones |
| `kick_scaling` | 1.0 | down (0 = every kick a full flash, the first version's look) for more flashes in music that isn't bass-driven |
| `level_weight` | 0.6 | down to make only kicks show, up for more glow from the bass line |
| `release_s` | 0.2 | up for a smoother glow, down for a choppier one |
| `gamma` | 2.0 | up for more contrast, down (1.0 = linear) for a brighter in-between |
| `min_brightness` | 0.0 | up (0.05) so the tree never goes fully dark |
| `noise_floor` | 0.00005 | from a recording of the hiss (below; the bass band measured ~0.00004), so hiss stays dark. Too high and quiet passages go dark: 0.0003 did that to quiet songs (their bass is ~0.0001–0.0002) |
| `silence_level` | 0.0002 | between the hiss and the quietest music on the whole line-in (measured Dec 2026: hiss ~0.00005–0.00007, quietest music 0.00055) |
| `silence_s` | 3.0 | how long silent before the patterns come back; 0 turns it off (dark between songs) |
| `decay_len` | 40 | frames of history that set what "loud" is (~2 s) |

Change them live on the website's **Options** page (sliders for all but `kick_scaling`,
`noise_floor`, `silence_level`, `silence_s` and `decay_len`, plus "Back to defaults"), or with
`./set_config.py <setting> <value>`. No restart needed either way.

**Tuning without watching the tree.** [tools/bass_meter.py](../tools/bass_meter.py) runs the
same analysis over a recording and prints a bar per frame, with `KICK` where it found one:

```bash
sudo systemctl stop led-strips                     # the sound card is free while it's stopped
arecord -D default -f S16_LE -r 32000 -c 2 -d 30 ~/clip.wav     # music playing
arecord -D default -f S16_LE -r 32000 -c 2 -d 10 ~/hiss.wav     # source paused
sudo systemctl start led-strips
venv/bin/python tools/bass_meter.py ~/hiss.wav --noise --quiet   # suggests noise_floor and silence_level
venv/bin/python tools/bass_meter.py ~/clip.wav --quiet   # quietest music on the whole line-in
venv/bin/python tools/bass_meter.py ~/clip.wav --set kick_sensitivity=1.4
```

The suggestions ignore a single click in the hiss recording (they use the 95th percentile).
Check that `silence_level` comes out well below the clip's "whole line-in: quietest" figure.

## The Arduino firmware

The Arduino Mega runs [arduino_code/led_control.ino](../arduino_code/led_control.ino). It
keeps its firmware when the Pi is rebuilt, so this is only needed to change it.

**How the Pi talks to it (protocol 2, since 2026-11-30).** Every message starts with the
byte `0xFF`, then a command (`0x00` + 3 colour bytes per LED, 1,044 for 348 LEDs, for a frame). Colours go up to 254,
so `0xFF` only ever means "a message starts here". After drawing each one, the Arduino
sends back `K`, and the Pi waits for that before sending the next frame. That matters
because the Arduino loses any byte that arrives while it's drawing (about 15 ms with
interrupts off). If a byte is lost anyway, the Arduino drops that one frame and picks up
again at the next `0xFF`, one frame later.

**Speed.** About 20 frames a second: a frame takes ~29 ms to reach the Arduino and ~20 ms to
draw. The link runs at 500,000 baud. 1,000,000 was tried (Dec 2026) and made no difference: the
Mega's USB chip delivers only ~52 kB/s whatever the baud rate.

The old firmware (protocol 1) had no start byte and no answer: it found frames only by
counting bytes, so one lost byte shifted every frame after it (wrong and shifted
colours) until the program restarted. `led_interface.py` still works with it: the Arduino
says which protocol it uses when it starts, and the log shows "Arduino firmware uses
protocol 1" or "2".

**In the log:** "N frame(s) not acknowledged by the Arduino" (at most once a minute) means
some frames lost bytes and were skipped. The odd one is harmless; many every minute means
a bad USB cable or connection. "Unexpected bytes from the Arduino (did it restart?)"
means it rebooted, for example from a power dip.

**Build and flash** (FastLED 3.7.8 and the tools from apt):

```bash
sudo apt-get install gcc-avr avr-libc avrdude arduino-mk arduino-core-avr
git clone --depth 1 --branch 3.7.8 https://github.com/FastLED/FastLED.git ~/Arduino/libraries/FastLED
cd /opt/led_strips/arduino_code
make                                  # builds build-mega-atmega2560/arduino_code_.hex
sudo systemctl stop led-strips        # frees the serial port
make upload                           # flashes it over USB (about 10 s)
sudo systemctl start led-strips
```

**Going back to the old firmware.** A full copy of the Arduino's flash from before the
change is in `~/arduino-backup/mega-flash-before-protocol2-2026-11-30.hex` (not in git):

```bash
sudo systemctl stop led-strips
avrdude -p atmega2560 -c wiring -P /dev/ttyACM0 -b 115200 -D \
    -U flash:w:$HOME/arduino-backup/mega-flash-before-protocol2-2026-11-30.hex:i
sudo systemctl start led-strips
```

## The website (Apache)

The site is [christmas_led_site](https://github.com/rakoskr6/christmas_led_site), checked
out (as `krakos`) at `/var/www/christmas_led_site`. Apache serves it on port 80 to the home
network only (the firewall blocks everything else). Open `http://pi.local/` or the Pi's IP.
Apache runs PHP as the `www-data` user.

**How a button works.** Each page carries a random token tied to the visitor's session.
Buttons send a POST with that token to a small PHP file (`start/`, `lights_all/`,
`lights_tree/`, `lights_pattern/`, `options/volume.php`), which checks it and then runs one
command. Requests without the token are refused, so a link or another website can't work
the lights.

| Button | Runs (as `www-data`) |
|---|---|
| Start / Stop | `sudo systemctl start` / `stop led-strips.service` |
| Pattern mode | `set_config.py mode static` |
| Music mode (all / tree only) | `set_config.py wireless_music true` / `false`, then `set_config.py mode music` |
| Volume slider | `website_set_volume.sh <0-100>` (`amixer`) |
| Options page: brightness and music-mode sliders, "Back to defaults" | `set_config.py <setting> <value>` for each one changed (only the settings in the site's `options/music_settings.php`, within its ranges) |

**What `www-data` is allowed to do**, set up by [install-website.sh](install-website.sh):
- read `status.log` and write `config.json` and `map_settings.json` in `/opt/led_strips` (that
  folder and those two files are in group `www-data`; everything else there is read-only to it);
- run exactly these `systemctl` commands with `sudo` ([sudoers-led-strips](sudoers-led-strips)):
  start and stop `led-strips.service`, and start and stop the four mapping jobs
  `led-mapper@photo`, `@scan`, `@build` and `@apply` (see
  [Mapping the LEDs](#mapping-the-leds-with-a-webcam));
- use the sound card's mixer (it's in the `audio` group).

**Everyday:**

| To | Run |
|---|---|
| Update the site after pushing changes | `cd /var/www/christmas_led_site && git pull` (no restart needed) |
| See errors from the PHP | `sudo tail -f /var/log/apache2/led-site-error.log` |
| See who visited | `sudo tail -f /var/log/apache2/led-site-access.log` |
| Restart Apache (after changing its config) | `sudo systemctl restart apache2` |
| Reinstall the config from this folder | `sudo bash /opt/led_strips/setup/install-website.sh` |

The `.git` folder, `README.md`, `.py` files and `lib.php` are never served (404), and there
are no folder listings.

Clicking a mode button rewrites `config.json`. That file isn't in git (it's gitignored), so the
website's changes never show up in `git status` or get in the way of a `git pull`. The starting
settings are in `config.example.json`, which `install-lights.sh` (or `install-website.sh`)
copies to `config.json` if it doesn't exist yet. If you change the example, copy the settings
you want into the live `config.json` by hand (or with `set_config.py`). If you add a new
setting to the code, add it to the example too: `set_config.py` adds a setting to the live
file only if it's in `config.example.json`, and refuses names it doesn't know.

## Base system (SSH and firewall)

`sudo bash /opt/led_strips/setup/base-system.sh` installs updates and automatic security
updates, installs the SSH and firewall files above, and enables the firewall at boot. It can
be run again safely. Before saving the firewall, it asks you to open a *new* SSH session
to prove you can still get in, and it rolls the rules back after 120 s if you don't confirm.

SSH is open to the internet through a port forward on the router (see step 5b of
MIGRATION.md), with three layers on top of keys-only logins: only `krakos` may log in,
the firewall allows at most 4 new connections a minute per address, and sshd blocks
misbehaving addresses for longer each time (up to a day). The home network is exempt from
the blocking.

- See who's knocking: `journalctl -u ssh --since today`
- See addresses sshd is currently blocking: `sudo journalctl -u ssh --since today | grep -i penalty`
- Check the live firewall: `sudo nft list ruleset`
- Allow another port from the home network: add it to both `tcp dport { 22, 80 }` lines
  in [nftables.conf](nftables.conf) and run the script again.

## Dynamic DNS (Namecheap)

The home IP can change, so a timer on the Pi tells Namecheap the current one every
10 minutes (and a minute after boot). It keeps the SSH name (a Dynamic DNS record on
the domain) pointing at the home IP.

- Settings: `/etc/namecheap-ddns.conf` (root only; not in git, it holds the Dynamic DNS
  password). Format: [ddns/namecheap-ddns.conf.example](ddns/namecheap-ddns.conf.example).
- Install or reinstall: `sudo bash /opt/led_strips/setup/ddns/install-ddns.sh`
- Last updates: `journalctl -u namecheap-ddns -n 5`
- Next run: `systemctl list-timers namecheap-ddns.timer`
- Update now: `sudo systemctl start namecheap-ddns`

Paste only the password itself: copying it from Namecheap's page can bring the word
"Refresh" (the button next to it) along, and the script then refuses the value.

Inside the house, the AT&T gateway's own DNS doesn't return the home IP for this name
(it answered `127.0.0.0`), so use `pi.local` or the Pi's local IP at home and the DNS name
away from home. To check what the internet sees: `dig +short <name> @dns1.registrar-servers.com`.

The Dynamic DNS password can only change this domain's dynamic records, not the
Namecheap account. If it ever leaks, make a new one in Namecheap (Advanced DNS →
Dynamic DNS) and put it in the settings file.

## Audio (ALSA)

ALSA is the Linux sound system. The card shows up as `audioinjectorpi`
(`arecord -l` lists it). To put the line-in mixer settings back and keep them across reboots:

```bash
sudo alsactl --file /opt/led_strips/setup/alsa/asound.state.RCA.thru.test restore 0
sudo alsactl store 0      # saved to /var/lib/alsa/asound.state, restored at every boot
```

`amixer sget 'Capture'` shows the input volume, which the website changes.

## Mapping the LEDs with a webcam

Image mode needs to know where each LED hangs, so it can colour each one from
the matching spot of a picture. That's `map.py`. Whenever the lights are hung
differently, make a new one with `tools/map_leds.py` and a USB webcam plugged
into the Pi (it shows up as `/dev/video0`; `v4l2-ctl --list-devices` lists it).
The webcam lights the LEDs one at a time and finds each one in its photo, so
nobody has to be at the tree.

### From the website

Open the website's Mapping page (`/mapping/`, also on the home page as "Map the LEDs").
It has a button for each step below, shows progress and the photos, and a "Use this
map" button that puts the new map in place for image mode (the old one is kept as
`map.py.old`). Its settings (LED brightness while scanning, camera exposure, what to do
with LEDs it can't see) are saved in `map_settings.json`.

How it works: each button starts a systemd job, [led-mapper@.service](led-mapper@.service)
(`led-mapper@photo`, `@scan`, `@build` or `@apply`), which runs `tools/map_leds.py web <job>`
as `krakos`. **Starting a job stops the lights**, since it needs the Arduino, and the lights
start again when the job finishes or is stopped (also when they were off before). Starting
the lights from the home page stops a running job. The jobs write their progress
(`status.json`) and photos to `/var/lib/led-map`, which the page reads; the three newest
scans are kept in `scans/`, and `latest` points at the newest. Logs:
`journalctl -u 'led-mapper@*'`. `install-website.sh` installs the job and the website's
permission to start it.

### From the command line

1. Put the webcam somewhere it can see the whole tree from the side people look
   at, where it won't move. Turn the room lights off.
2. Check the framing. The lights have to be stopped, since the tool needs the Arduino:

   ```bash
   cd /opt/led_strips
   sudo systemctl stop led-strips
   venv/bin/python tools/map_leds.py photo       # saves ~/led_map/framing.jpg
   ```

3. Scan (a few minutes), then start the lights again:

   ```bash
   venv/bin/python tools/map_leds.py scan        # photos go in ~/led_map/<date>_<time>/
   sudo systemctl start led-strips
   ```

4. Build `map.py` from the photos. This needs neither the webcam nor the
   Arduino, so it can be re-run with other settings:

   ```bash
   venv/bin/python tools/map_leds.py build ~/led_map/<date>_<time>
   ```

   It says how many LEDs it found and which it didn't, and saves
   `map_preview.jpg` in the scan folder: green numbers where LEDs were found,
   red where a position was guessed.

LEDs the webcam can't see (behind the tree) are listed in `map.py` as
`hidden_leds`. By default their position is guessed: spread evenly between the
nearest LEDs on either side that it did see, so the back of the tree shows
roughly what the front shows. `build ... --hidden dark` leaves them dark in
image mode instead. An LED found far from both of its neighbours is taken to be a
reflection and treated the same way.

If a few LEDs come out wrong, re-take just those into the same folder and build
again: `scan --leds 120-140 --out ~/led_map/<date>_<time>`. If the LEDs bloom
into big blobs, scan with a lower `--level` (default 120 of 254), or fix the
exposure with `--exposure` (in the camera's own units; `v4l2-ctl -d /dev/video0 --list-ctrls`
shows the range). `--help` lists everything.

Restart the lights after `build` so image mode reads the new `map.py`.

### From a laptop or Surface instead

`tools/map_remote.py` does the same with the webcam of the computer you're on,
so no webcam has to be plugged into the Pi. This computer takes the photos and
finds the LEDs; the Pi only lights them, as told over **one SSH connection**
(`map_leds.py serve` on the Pi, which answers each frame once it's on the strip).
The finished map goes back the same way (`map_leds.py receive-map`), with the old
one kept as `map.py.old`.

What it needs:
- SSH to the Pi with a key, without a password. On Windows it uses the ssh in WSL (the
  Windows Subsystem for Linux) if that's installed, with WSL's own keys; `--ssh ssh` uses
  Windows' own ssh instead. WSL 1 can't look up `pi.local`, so the script looks it up on
  the Windows side and hands WSL the address: check with `wsl ssh krakos@192.168.1.219 true`.
  If ssh says *Host key verification failed*, it remembers the old Pi's key for that name
  or address: `ssh-keygen -R <name or address>`, then connect once and accept the new key.
- The Pi on the same branch as this computer, so both agree on the commands.
- `sudo` without a password for `krakos` on the Pi, so the mapper can stop the lights
  while it scans and start them again afterwards. Without it, stop the lights from the
  website first.
- On the computer, Python 3 and, from the repo folder:

  ```powershell
  python -m venv venv
  venv\Scripts\pip install numpy scipy pillow pyserial websocket-client opencv-python
  ```

Then, with the computer propped up where it sees the whole tree and won't move,
room lights off:

```powershell
venv\Scripts\python tools\map_remote.py cameras            # a photo from each webcam, in ~\led_map
venv\Scripts\python tools\map_remote.py photo --camera 1   # every LED dim: check the framing
venv\Scripts\python tools\map_remote.py scan --camera 1    # a few minutes, then finds the LEDs here
venv\Scripts\python tools\map_remote.py push ~\led_map\<date>_<time>
```

On a Surface, camera 0 is the front one and 1 the rear one. `scan` opens
`map_preview.jpg` when it's done; `push` sends the map and restarts the lights so
image mode uses it. `build <scan> --hidden dark` re-finds the LEDs without
re-scanning. If photos show the previous LED (the map comes out shifted by one
along the strip), raise `--settle` (seconds to wait for a fresh frame, default 0.3).
Each command opens one SSH connection, and the Pi's firewall allows 4 a minute.
`--pi user@host` (or `LED_PI`) points it at another address.
