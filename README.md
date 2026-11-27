# trlcd – stream pictures to a Thermalright LCD (USB `0416:5302`)

A single Python file ([trlcd.py](trlcd.py)) that does one thing: send pictures to the display.
No GUI, no daemon, no sensors, no themes. Meant for Linux; Windows and macOS should work as well
with the notes below.

**Tested on real hardware** with a Trofeo Vision 1280×480 (PM 128, SUB 1, firmware 4.07):

- Linux, `--backend usb` (default): handshake, test image, MJPEG stream from the test server – both
  passed through unchanged (baseline JPEG with 4:2:0) and re-encoded (`-r 180`).
- Windows 11, `--backend hid`: handshake, test image, animation and frame rate measurement (see "Frame rate").

Not yet tested on hardware: macOS, `--backend hid` on Linux, `--backend usb` on Windows.

Dependencies: Python ≥ 3.8, [pyusb](https://pypi.org/project/pyusb/) (+ libusb-1.0), [Pillow](https://pypi.org/project/Pillow/).

The protocol knowledge comes from [thermalright-trcc-linux](https://github.com/Lexonight1/thermalright-trcc-linux) (GPL-3.0),
mainly `doc/PROTOCOL_USBLCDNEW.md`, `src/trcc/adapters/device/hid_lcd.py` and `src/trcc/core/protocol.py`.

## Installation (Linux)

```sh
sudo apt install python3-venv libusb-1.0-0      # Debian/Ubuntu; Fedora: libusb1, Arch: libusb
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# access without root:
sudo cp 70-thermalright-lcd.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
# then unplug the cooler's USB cable once and plug it in again
```

## Usage

```sh
.venv/bin/python trlcd.py info                 # handshake: PM/SUB byte, resolution, encoding
.venv/bin/python trlcd.py test                 # test image (arrow and "TOP" must be at the top)
.venv/bin/python trlcd.py show picture.png     # still image, stays until Ctrl+C
.venv/bin/python trlcd.py show anim.gif        # animated GIF in a loop
.venv/bin/python trlcd.py show folder/ -i 10   # slide show, 10 s per picture
.venv/bin/python trlcd.py show live.png --watch   # send again as soon as the file changes
.venv/bin/python trlcd.py stream http://host:8080/stream.mjpg   # show an MJPEG stream
ffmpeg -re -i video.mp4 -f mjpeg - | .venv/bin/python trlcd.py stream -   # JPEGs over stdin
```

Options for all commands:

| Option | Meaning |
|---|---|
| `-r/--rotate 0\|90\|180\|270` | Orientation. Default 0 (90 for panels mounted upright, from the SUB byte). If the picture is turned or upside down: turn it here. Thermalright mounts the same panel differently depending on the cooler – the Trofeo Vision tested here (1280×480, PM 128, SUB 1) needs `-r 180`. |
| `--fit cover\|contain\|stretch` | Scaling: fill and crop (default), fit with borders, distort |
| `-q/--quality 1-100` | JPEG quality (JPEG panels only), default 95. Below 90 also half colour resolution (4:2:0): much smaller frames, coloured edges may fray slightly. See "Frame rate" |
| `-b/--backend usb\|hid` | `usb` = pyusb/libusb (default, proven). `hid` = hidapi (see below) |
| `-v` / `-vv` | Progress / debug output |

`info` also shows the size pictures are scaled to (e.g. `1280x480`) –
pictures of exactly that size are shown 1:1.

`--watch` is the simplest interface for other programs: any script writes `live.png`
regularly (best atomically: write `live.tmp.png`, then rename it), and `trlcd` sends each new
version to the display at once.

### MJPEG stream

`trlcd.py stream URL` reads an HTTP MJPEG stream (`multipart/x-mixed-replace`, as webcams,
OctoPrint, motion, ffmpeg, … deliver it) or, with `-`, concatenated JPEGs from stdin.

- **Always the newest picture:** if the stream is faster than the panel (~55 fps), pictures are
  skipped instead of queued – no growing delay.
- **Pause:** if the stream stalls, the last picture stays (keepalive). If the connection
  breaks, it connects again every 2 s. If no picture arrives at all at the start, `trlcd` exits.
- **Passed through without re-encoding:** if a frame already fits exactly (the panel takes JPEG,
  size = panel size, e.g. 1280×480, no turn needed, baseline JPEG in colour, ≤ 450 KB), it goes to
  the display byte for byte – practically no CPU. Otherwise it is decoded, scaled (`--fit`),
  turned and encoded again (`-q`); about 5 ms per frame at 1280×480, about 23 ms at 1920×1080.
  Which way is taken is printed at the start (`passed through unchanged` or
  `re-encoded: <reason>`). `--reencode` always forces re-encoding.
- **For the Trofeo Vision with `-r 180`:** a frame can only be passed through if the stream
  already delivers the picture upside down – then `trlcd.py stream URL -r 0`. If it delivers it
  upright (e.g. because a browser shows it as well), use `-r 180`; then it is re-encoded.

To try it without a project of your own, [demo_mjpeg_server.py](demo_mjpeg_server.py) serves the
counter as a stream (standard library and Pillow only); it is also a template for what the stream
has to look like:

```sh
.venv/bin/python demo_mjpeg_server.py --rotate 180          # terminal 1
.venv/bin/python trlcd.py stream http://127.0.0.1:8080/ -r 0   # terminal 2: passed through unchanged
```

### As a Python library

```python
from PIL import Image
from trlcd import ThermalrightLCD

with ThermalrightLCD(orientation=0, fit="cover", quality=95) as lcd:
    print(lcd.info, lcd.size)              # e.g. "1280x480 JPEG, PM=128 SUB=1 ...", (1280, 480)
    lcd.send(Image.open("picture.png"))
    lcd.hold(10)                           # show for 10 s (sends again every second)

    for frame in my_frames():              # a stream of your own
        lcd.send(frame)                    # ~ as fast as USB and encoding allow
```

Important: the panel falls back to its logo after a few seconds without a new frame.
A still image therefore has to be repeated – `hold()` or `keepalive()` (call it in your own
loop) do that (once per second).

### Frame rate

Measured on the Trofeo Vision 1280×480 (Windows, `--backend hid`), frames sent back to back:

| Picture content | Quality | Frame | fps |
|---|---|---|---|
| gradient / text / flat graphics | 95 | 44 KB | ~55 |
| detailed (fractal) | 95 | 132 KB | ~28 |
| detailed (fractal) | 80 | 48 KB | ~55 |
| noise (worst case) | 80 | 397 KB | ~9.5 |

Two limits: more than ~55 fps never works, even with tiny frames (presumably the panel does not
decode or show faster). With large frames the transfer limits at ~3.7 MB/s.
To animate photo-like content fast, lower `-q` (e.g. 80).
`demo_counter.py` shows a running number with the frame rate reached:
`python demo_counter.py -b hid -r 180 --fps 60 --count 60`.

### Standby (display goes dark)

When no more pictures arrive, the display shows the Thermalright logo after a short time. If Linux
lets the USB device save power ("autosuspend"), the kernel then puts it to sleep and the display
goes **dark**. The tricky part: if you simply connect again afterwards, it answers normally and
accepts pictures – but shows nothing. Only unplugging and plugging in again or a USB reset
(`sudo usbreset 0416:5302`, package `usbutils`) brings it back; the logo appears 2–3 s later.

That is why [70-thermalright-lcd.rules](70-thermalright-lcd.rules) forbids the kernel to put the
display to sleep (`power/control="on"`): when idle, the logo then stays. While `trlcd` runs, the
display cannot fall asleep anyway – not even when a stream stalls.

A rule loaded later can allow sleep again. That happened with the rule of trcc-linux
(`70-trcc-lcd.rules`, sleep after 10 s) – without it the logo stays:

- if it is in `/etc/udev/rules.d/` (from `trcc system setup`): delete it, or replace `"auto"` with
  `"on"` there in the `power/control` line for `5302`;
- if it is only in `/usr/lib/udev/rules.d/` (package): an empty file of the same name in `/etc`
  switches it off without touching the package: `sudo touch /etc/udev/rules.d/70-trcc-lcd.rules`.

Then `sudo udevadm control --reload-rules` and unplug the cable once and plug it in again.

### Autostart (systemd)

A systemd service starts `trlcd` at boot and starts it again if it ends.

**1. Put the files in a fixed place:**

```sh
sudo mkdir -p /opt/trlcd
sudo cp trlcd.py requirements.txt /opt/trlcd/
sudo python3 -m venv /opt/trlcd/.venv
sudo /opt/trlcd/.venv/bin/pip install -r /opt/trlcd/requirements.txt
```

**2. Create the service**, `/etc/systemd/system/trlcd.service`:

```ini
[Unit]
Description=Thermalright LCD
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=/opt/trlcd/.venv/bin/python -u /opt/trlcd/trlcd.py stream http://127.0.0.1:8080/ -r 180
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

- Adapt the URL and `-r` to your own project and panel. Instead of a stream, e.g.
  `show /opt/trlcd/pictures -i 15` works too.
- If the project that delivers the stream runs as a systemd service itself, add its name to
  `Wants=` and `After=` (e.g. `myproject.service`); then `trlcd` starts only after it.
- `-u` switches off output buffering; otherwise messages such as `passed through unchanged`
  show up in the journal late.

**3. Enable and start:**

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now trlcd
journalctl -u trlcd -f          # watch the output
```

What happens when something is missing:

- **The stream or the display is missing at the start** (project not running yet, display not
  detected yet): `trlcd` exits, systemd starts it again 3 s later, until both are there.
- **The stream breaks while running:** `trlcd` connects again every 2 s and keeps showing the
  last picture meanwhile.
- **The USB connection is lost while running** (e.g. unplugged): `trlcd` connects again every
  2 s.

Like this the service runs as root and may therefore access the display without further ado. The
udev rule is needed all the same, so that Linux does not put the display to sleep (see "Standby").

To run the service as a normal user, add the line `User=yourname` under `[Service]`. Then in the
udev rule replace `TAG+="uaccess"` with `GROUP="plugdev"` and add the user to that group
(`sudo usermod -aG plugdev yourname`). `uaccess` gives access only to the user logged in at the
desktop, and at boot no one is logged in yet.

## Windows / macOS

`pip install -r requirements.txt` additionally installs `libusb-package` (it brings libusb along).

- **Windows, `--backend usb`**: the display is registered as a HID device; libusb needs the
  **WinUSB** driver for it. Install WinUSB for `0416:5302` with [Zadig](https://zadig.akeo.ie/).
- **`--backend hid`** (`pip install hidapi`): talks to the display through HID output reports,
  without swapping the driver. Tested and working on Windows 11 with a Trofeo Vision (firmware
  4.07) – on Windows the easier way. On Linux meant only as a fallback; there the default
  `--backend usb` works.

## Troubleshooting

| Message / symptom | Cause |
|---|---|
| `permission denied` | udev rule missing, or the cable not plugged in again after installing |
| `device busy` | another program (trcc, TRCC under Wine, …) holds the device |
| `no USB device 0416:5302 found` | not connected – check `lsusb \| grep 0416` |
| `handshake failed` | start with `-vv` and look at the output (see firmware 4.07 below) |
| `NOT in catalog - resolution guessed` | unknown PM byte, resolution guessed (320x320). Note PM/SUB and extend the table `_FBL`/`_PM_TO_FBL` |
| picture turned / mirrored / upside down | `trlcd.py test -r 90` (or 180/270) until "TOP" is at the top |
| display shows the logo again after a short time | no more frames arrive – process ended? (`--once` ends on purpose) |
| display is dark, `trlcd` runs without errors, but no picture | it was in USB standby: unplug and plug in again or `sudo usbreset 0416:5302`. To keep it from happening again, see "Standby" |

**Firmware 4.07** (USB `bcdDevice`, shown in the `info` output): Thermalright ships several
different panels under this firmware number. According to trcc-linux most of them (e.g. Trofeo
Vision 1280×480) answer the normal handshake – that is the way `trlcd` goes. One variant (Frozen
Warframe SE, trcc issue #228) instead restarts on the handshake packet and wants a special mode
(no init packet, a short 8-byte answer, HID reports, 240×320 portrait without turning). `trlcd`
deliberately does **not** implement it, because it is not reliably confirmed on real hardware in
trcc either. If `info` fails: keep the output of `-vv`; then it can be added specifically.

## The protocol in short

- USB: interface 0, OUT endpoint `0x02`, IN endpoint `0x81` (Linux: `usbhid` is detached).
- **Handshake**: send 512 bytes `DA DB DC DD` + 8×`00` + `01` + zeros, read 512 bytes.
  The answer is valid if it starts with `DA DB DC DD` and byte 12 = `01`.
  Byte 5 = **PM** (panel type), byte 4 = **SUB** (variant/mounting), the serial number from byte 20 on.
- PM → FBL → resolution and encoding (tables in `trlcd.py`), e.g. PM 58 → 320×240 RGB565,
  PM 128 → 1280×480 JPEG, PM 36 → 240×240 RGB565.
- **Frame**: 20-byte header `DA DB DC DD | 02 00 | mode | W H | 02 00 00 00 | length (LE32)`
  (`mode` = `00 00` + width/height for JPEG, `01 00` + a fixed `240×320` for RGB565), then the
  payload, padded with zeros to a multiple of 512 and written **in 512-byte chunks** (a single
  large transfer is ignored by the firmware).
- RGB565 little-endian (big-endian for FBL 49/100–102); JPEG at most 450,000 bytes.
- Non-square panels get the frame turned before encoding
  (e.g. 320×240 → 90° clockwise → 240×320), table `_ROTATION`.

## License

GPL-3.0-or-later ([LICENSE](LICENSE)), like thermalright-trcc-linux, where the protocol knowledge
and the panel tables come from.
