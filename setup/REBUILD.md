# Rebuilding the LED Pi from a blank SD card

The ordered steps to get back to the current setup on a Raspberry Pi 3 Model B.
[README.md](README.md) explains each piece; [../MIGRATION.md](../MIGRATION.md) records why
things are the way they are. All scripts are safe to run again.

If you have a recent image of the SD card, restoring that is faster. Use this when you don't.

## 0. Before you start: what isn't in git

| What | Where it lived | If it's lost |
|---|---|---|
| `network.cfg` (Pixelblaze addresses) | `/opt/led_strips/network.cfg` | Write a new one (format in [../README.md](../README.md)) |
| Live `config.json` settings | `/opt/led_strips/config.json` | `install-lights.sh` makes a new one from `config.example.json`; re-pick settings on the website |
| Dynamic DNS password | `/etc/namecheap-ddns.conf` | Namecheap → Advanced DNS → Dynamic DNS shows it (or refresh it) |
| Your SSH public keys | `~/.ssh/authorized_keys` | Imager adds your PC's key; add the phone's and any others again |
| GitHub key for the Pi | `~/.ssh/id_ed25519` | Make a new one (step 2) and add it to GitHub |
| Router: Pi's fixed IP, port 22 forward | AT&T gateway | Step 8 |
| Namecheap DNS record (`pi`, A + Dynamic DNS) | Namecheap | Stays there; step 7 updates it |
| Mixer volume tweaks | `/var/lib/alsa/asound.state` | Step 4 sets the default (line-in, 74%) |

Copy `network.cfg` and `config.json` off the old card (or a backup) before wiping it.

## 1. Flash the card (Raspberry Pi Imager)

- **OS:** Raspberry Pi OS Lite (64-bit), Trixie or newer. No desktop.
- **Settings:** hostname `pi`; user `krakos` with a password (needed for `sudo`); time zone;
  **no Wi-Fi** (the Pi is on Ethernet); SSH on, **public-key authentication only**, with your
  PC's public key.
- Boot it on Ethernet and log in: `ssh krakos@pi.local`.

## 2. First login: updates, git, GitHub key, the repo

```bash
sudo apt update && sudo apt full-upgrade -y && sudo apt install -y git
git config --global user.name "Kyle Rakos"
git config --global user.email "<your GitHub email>"
ssh-keygen -t ed25519            # then add ~/.ssh/id_ed25519.pub to GitHub (Settings → SSH keys)
ssh -T git@github.com            # check: fingerprint SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU
sudo mkdir -p /opt/led_strips && sudo chown "$USER": /opt/led_strips
git clone git@github.com:rakoskr6/led_strips.git /opt/led_strips
```

Then copy `network.cfg` (and `config.json` if you kept it) into `/opt/led_strips`. Without a
kept `config.json`, step 4 makes one from `config.example.json`.

## 3. Base system: updates, SSH, firewall

```bash
sudo bash /opt/led_strips/setup/base-system.sh
```

When it pauses, open a **second** SSH session to prove you can still get in, then type `yes`.
(Automatic security updates; SSH keys only, `krakos` only, blocking of misbehaving addresses;
firewall: SSH and HTTP from the home network, SSH from the internet rate-limited.)

## 4. The lights: sound card, Python, service

```bash
sudo bash /opt/led_strips/setup/install-lights.sh   # sets config.txt
sudo reboot
sudo bash /opt/led_strips/setup/install-lights.sh   # after the reboot: mixer, venv, service
```

Check: `arecord -l` shows `audioinjectorpi`; `systemctl status led-strips` is running;
`journalctl -u led-strips -f` shows "Arduino says: Program Started", "Arduino firmware uses
protocol 2" and the Pixelblazes connecting. (The Arduino keeps its firmware, so a rebuild of the
Pi doesn't need it reflashed.)

If Imager set up Wi-Fi anyway, delete it: `nmcli connection show`, then
`sudo nmcli connection delete <wifi name>`, and remove the `wifis:` part of
`/boot/firmware/network-config` (it holds the password in plain text).

## 5. Tests (optional)

```bash
cd /opt/led_strips && venv/bin/python -m unittest discover -s tests
```

## 6. Website

```bash
sudo mkdir -p /var/www/christmas_led_site && sudo chown "$USER": /var/www/christmas_led_site
git clone git@github.com:rakoskr6/christmas_led_site.git /var/www/christmas_led_site
sudo bash /opt/led_strips/setup/install-website.sh
```

Check: `http://pi.local/` from a phone or PC at home; Start/Stop and the mode buttons work.

## 7. Dynamic DNS (for SSH from outside)

```bash
sudo bash /opt/led_strips/setup/ddns/install-ddns.sh     # creates /etc/namecheap-ddns.conf
sudo nano /etc/namecheap-ddns.conf    # DDNS_DOMAIN and the Dynamic DNS password (only the password,
                                      # not the "Refresh" label next to it on Namecheap's page)
sudo bash /opt/led_strips/setup/ddns/install-ddns.sh     # prints "pi.<domain> -> <home IP>"
```

## 8. Router (AT&T BGW320, `192.168.1.254`, Device Access Code on the sticker)

- **Home Network → IP Allocation:** give the Pi's Ethernet a fixed private address
  (and the Pixelblazes, so `network.cfg` stays right).
- **Firewall → NAT/Gaming:** forward TCP 22 to the Pi. Only one device can have port 22.
- Test from a phone on mobile data: `ssh krakos@pi.<domain>`. At home use `pi.local`
  (the gateway's own DNS answers `127.0.0.0` for the public name).

## 9. Finally

- Optional: `echo dtoverlay=disable-bt | sudo tee -a /boot/firmware/config.txt` (Bluetooth isn't used).
- Make an image of the SD card, so next time you can skip all of this.
