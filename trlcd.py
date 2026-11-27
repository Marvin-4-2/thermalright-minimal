#!/usr/bin/env python3
"""trlcd - minimal image streamer for Thermalright LCD panels (USB 0416:5302).

Speaks the "HID type 2" protocol (DA DB DC DD magic) of the Thermalright
coolers that enumerate as 0416:5302 -- Frozen Warframe SE / 360, Trofeo
Vision LCD, Assassin Spirit 120 Vision and others.  The protocol facts and
the panel tables below come from the thermalright-trcc-linux project
(doc/PROTOCOL_USBLCDNEW.md, src/trcc/adapters/device/hid_lcd.py,
src/trcc/core/protocol.py), which reverse-engineered the vendor's Windows app.

Library use::

    from PIL import Image
    from trlcd import ThermalrightLCD

    with ThermalrightLCD() as lcd:            # open USB + handshake
        print(lcd.info)                       # PM/SUB bytes, resolution, ...
        lcd.send(Image.open("picture.png"))   # fit, rotate, encode, send
        lcd.hold(10)                          # keep it on the glass for 10 s

The panel falls back to its boot logo when frames stop arriving, so a still
image has to be re-sent about once per second: ``hold()`` does that, or call
``keepalive()`` from your own loop.

``trlcd.py stream URL`` shows an MJPEG stream (or JPEGs piped to stdin); its
frames go to the panel unchanged when they already fit it, see ``stream_packet``.
"""
from __future__ import annotations

import argparse
import io
import logging
import struct
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageSequence
except ImportError:  # pragma: no cover
    sys.exit("Pillow is missing:  pip install Pillow")

log = logging.getLogger("trlcd")

VID, PID = 0x0416, 0x5302

# -- wire constants ---------------------------------------------------------
MAGIC = b"\xda\xdb\xdc\xdd"
REPORT = 512                  # handshake size, frame alignment and write size
EP_OUT, EP_IN = 0x02, 0x81    # used only if the descriptors cannot be read
HANDSHAKE_TIMEOUT_MS = 5000
HANDSHAKE_ATTEMPTS = 3
WRITE_TIMEOUT_MS = 1000       # per 512-byte write
MAX_JPEG_BYTES = 450_000      # the firmware silently drops bigger JPEG frames
DEFAULT_QUALITY = 95          # JPEG quality; lower = smaller frames = higher fps
KEEPALIVE_S = 1.0             # resend cadence for a still image
FRAME_SETTLE_S = 0.001        # vendor app's pause after each frame
# Pillow < 9.1 has no Transpose / Resampling enums.
_TRANSPOSE = getattr(Image, "Transpose", Image)
_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS
# Clockwise rotation by N degrees (Pillow's ROTATE_* turn counter-clockwise).
_CW = {90: _TRANSPOSE.ROTATE_270, 180: _TRANSPOSE.ROTATE_180, 270: _TRANSPOSE.ROTATE_90}


class LcdError(RuntimeError):
    """Anything that stops us from talking to the panel."""


# ===========================================================================
# Panel geometry -- which resolution / encoding / rotation the PM byte means
# ===========================================================================

@dataclass(frozen=True)
class Panel:
    """How one panel wants its frames, derived from the handshake's PM/SUB."""
    width: int
    height: int
    jpeg: bool = False            # JPEG payload, else RGB565
    big_endian: bool = False      # RGB565 byte order
    rotate: bool = False          # non-square: wire frame turned by base +/- orientation
    base: int = 0                 # clockwise wire rotation at orientation 0
    invert: bool = True           # orientation is subtracted (True) or added
    row_px: int = 0               # RGB565 framebuffer row wider than the frame
    portrait_mounted: bool = False  # SUB byte says the panel sits portrait

    @property
    def size(self) -> tuple[int, int]:
        return (self.width, self.height)


_P = Panel
# FBL code -> panel.  For this USB id the FBL is derived from the PM byte.
_FBL: dict[int, Panel] = {
    36: _P(240, 240),
    37: _P(240, 240),
    49: _P(320, 240, big_endian=True, rotate=True),
    50: _P(320, 240, rotate=True),
    51: _P(320, 240, rotate=True),
    52: _P(320, 240, rotate=True),
    53: _P(320, 240, rotate=True),
    54: _P(360, 360, jpeg=True),
    58: _P(320, 240, rotate=True),
    59: _P(640, 172, rotate=True, row_px=176),
    60: _P(320, 176, rotate=True),
    64: _P(640, 480, rotate=True),
    72: _P(480, 480),
    100: _P(320, 320, big_endian=True),
    101: _P(320, 320, big_endian=True),
    102: _P(320, 320, big_endian=True),
    114: _P(1600, 720, jpeg=True, rotate=True),
    128: _P(1280, 480, jpeg=True, rotate=True),
    129: _P(480, 480),
    192: _P(1920, 462, jpeg=True, rotate=True),
    224: _P(854, 480, jpeg=True, rotate=True),
}
_UNKNOWN = _P(320, 320, big_endian=True)
_RGB565_SUBS = {54: {4}}          # FBL 54 takes RGB565 instead of JPEG at SUB 4

_PM_TO_FBL = {
    5: 50, 7: 64, 9: 224, 10: 224, 11: 224, 12: 224, 13: 224, 14: 64,
    15: 224, 16: 224, 17: 224, 18: 224, 20: 224, 32: 100, 50: 50,
    63: 114, 64: 114, 65: 192, 66: 192, 68: 192, 69: 192,
}
_PM_SUB_TO_FBL = {(1, 48): 114, (1, 49): 192}
# FBL codes shared by several resolutions: the PM byte picks one.
_SIZE_BY_PM: dict[int, dict[int, tuple[int, int]]] = {
    192: {1: (1920, 462), 65: (1920, 462), 66: (1920, 462),
          68: (1280, 480), 69: (1920, 440)},
    224: {9: (854, 480), 10: (960, 540), 11: (854, 480), 12: (800, 480),
          13: (960, 320), 15: (640, 172), 16: (960, 540), 17: (960, 320),
          18: (960, 320), 20: (854, 480)},
}
# (width, height, jpeg) -> (base, invert, alt_base, alt_subs): the vendor's
# wire rotation; alt_base replaces base when the SUB byte is in alt_subs.
_NO_ALT: frozenset[int] = frozenset()
_ROTATION: dict[tuple[int, int, bool], tuple[int, bool, int | None, frozenset[int]]] = {
    (320, 320, True): (0, True, None, _NO_ALT),
    (480, 480, True): (0, True, None, _NO_ALT),
    (320, 240, True): (0, True, None, _NO_ALT),
    (1600, 720, True): (180, True, 0, frozenset({3})),
    (854, 480, True): (0, False, None, _NO_ALT),
    (800, 480, True): (0, False, None, _NO_ALT),
    (1280, 480, True): (0, True, 90, frozenset({2})),
    (960, 320, True): (180, True, 0, frozenset({0, 1, 2, 3, 4})),
    (960, 540, True): (0, True, 180, frozenset({5, 7})),
    (1920, 462, True): (180, True, 0, frozenset({2, 3, 4})),
    (1920, 440, True): (180, True, 0, frozenset({2, 3, 4})),
    (640, 480, True): (0, True, None, _NO_ALT),
    (360, 360, True): (0, True, None, _NO_ALT),
    (640, 172, True): (0, True, None, _NO_ALT),
    (240, 240, False): (0, True, None, _NO_ALT),
    (320, 320, False): (0, True, None, _NO_ALT),
    (360, 360, False): (0, True, None, _NO_ALT),
    (480, 480, False): (0, True, None, _NO_ALT),
    (640, 172, False): (270, True, 90, frozenset({5})),
}
_DEFAULT_ROTATION = (90, True, None, _NO_ALT)
# Resolution -> lowest SUB byte meaning "physically mounted portrait".
_PORTRAIT_MIN_SUB = {
    (320, 176): 5, (640, 172): 5, (640, 480): 5, (800, 480): 5, (854, 480): 5,
    (960, 320): 5, (960, 540): 5, (1920, 440): 5, (1920, 462): 6,
}


def panel_for(pm: int, sub: int) -> tuple[Panel, int, bool]:
    """Panel for the handshake's PM/SUB bytes -> ``(panel, fbl, known)``.

    ``known`` is False when the catalog had to guess the resolution.
    """
    fbl = _PM_SUB_TO_FBL.get((pm, sub), _PM_TO_FBL.get(pm, pm))
    panel = _FBL.get(fbl)
    known = panel is not None
    if panel is None:
        panel = _UNKNOWN
    by_pm = _SIZE_BY_PM.get(fbl)
    if by_pm is not None:
        known = known and pm in by_pm
        width, height = by_pm.get(pm, panel.size)
        panel = replace(panel, width=width, height=height)
    jpeg = panel.jpeg and sub not in _RGB565_SUBS.get(fbl, ())
    base, invert, alt_base, alt_subs = _ROTATION.get(
        (panel.width, panel.height, jpeg), _DEFAULT_ROTATION)
    if alt_base is not None and sub in alt_subs:
        base = alt_base
    floor = _PORTRAIT_MIN_SUB.get(panel.size)
    panel = replace(panel, jpeg=jpeg, base=base, invert=invert,
                    portrait_mounted=floor is not None and sub >= floor)
    return panel, fbl, known


def wire_angle(panel: Panel, orientation: int) -> int:
    """Clockwise rotation applied to the frame right before encoding."""
    if panel.rotate:
        signed = -orientation if panel.invert else orientation
        return (panel.base + signed) % 360
    return (360 - orientation) % 360


def canvas_size(panel: Panel, orientation: int) -> tuple[int, int]:
    """Size an image is composed at: the panel turned to *orientation*."""
    if panel.rotate and orientation in (90, 270):
        return (panel.height, panel.width)
    return panel.size


# ===========================================================================
# Frame building
# ===========================================================================

def _flatten(img: Image.Image) -> Image.Image:
    """RGB copy of *img*, transparency composited onto black."""
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        out = Image.new("RGB", rgba.size, (0, 0, 0))
        out.paste(rgba, mask=rgba.getchannel("A"))
        return out
    return img.convert("RGB")


def fit_image(img: Image.Image, size: tuple[int, int], mode: str = "cover") -> Image.Image:
    """Scale *img* to *size*: ``cover`` crops, ``contain`` letterboxes,
    ``stretch`` ignores the aspect ratio."""
    rgb = _flatten(img)
    if rgb.size == size:
        return rgb
    if mode == "stretch":
        return rgb.resize(size, _LANCZOS)
    if mode == "contain":
        return ImageOps.pad(rgb, size, _LANCZOS, color=(0, 0, 0))
    return ImageOps.fit(rgb, size, _LANCZOS)


# RGB565 = RRRRRGGG GGGBBBBB, built with per-channel lookup tables so it stays
# in Pillow's C code (no numpy needed).  Truncating, like the vendor's encoder.
_HI_R = [v & 0xF8 for v in range(256)]
_HI_G = [v >> 5 for v in range(256)]
_LO_G = [((v >> 2) & 0x07) << 5 for v in range(256)]
_LO_B = [v >> 3 for v in range(256)]


def encode_rgb565(img: Image.Image, big_endian: bool = False, row_px: int = 0) -> bytes:
    """RGB image -> raw RGB565, rows centred in *row_px*-wide rows if wider."""
    r, g, b = img.convert("RGB").split()
    hi = ImageChops.add(r.point(_HI_R), g.point(_HI_G))
    lo = ImageChops.add(g.point(_LO_G), b.point(_LO_B))
    data = Image.merge("LA", (hi, lo) if big_endian else (lo, hi)).tobytes()
    if row_px > img.width:
        row, stride = img.width * 2, row_px * 2
        pad = bytes((stride - row) // 2)
        tail = bytes(stride - row - len(pad))
        data = b"".join(pad + data[i:i + row] + tail for i in range(0, len(data), row))
    return data


def encode_jpeg(img: Image.Image, quality: int = DEFAULT_QUALITY,
                max_bytes: int = MAX_JPEG_BYTES) -> bytes:
    """JPEG at *quality*, stepping it down only if the firmware's size limit
    is exceeded.  Full colour resolution (4:4:4) from quality 90 up, half
    (4:2:0) below - much smaller, colour edges may fringe slightly."""
    data = b""
    for q in [quality] + [q for q in (85, 75, 60, 45, 30) if q < quality]:
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=q, subsampling=0 if q >= 90 else 2)
        data = buf.getvalue()
        if len(data) <= max_bytes:
            return data
    log.warning("JPEG frame is %d bytes even at quality %d", len(data), q)
    return data


def build_packet(payload: bytes, jpeg: bool, size: tuple[int, int]) -> bytes:
    """20-byte picture header + payload, zero-padded to a multiple of 512."""
    if jpeg:
        mode, (width, height) = 0, size
    else:
        mode, width, height = 1, 240, 320     # vendor app hardcodes this for RGB565
    header = MAGIC + struct.pack("<HHHHII", 2, mode, width, height, 2, len(payload))
    packet = header + payload
    return packet + bytes(-len(packet) % REPORT)


# ===========================================================================
# Transports
# ===========================================================================

def _usb_error(action: str, err: Exception) -> LcdError:
    errno = getattr(err, "errno", None)
    if errno == 13:
        hint = ("permission denied - install the udev rule "
                "(70-thermalright-lcd.rules, see README) and replug, or run as root")
    elif errno == 16:
        hint = "device busy - is another program (TRCC, trcc-linux, ...) using it?"
    elif sys.platform == "win32":
        hint = ("on Windows the libusb backend needs the WinUSB driver (install it "
                "with Zadig) - or try --backend hid")
    else:
        return LcdError(f"{action} failed: {err}")
    return LcdError(f"{action} failed: {hint} ({err})")


class UsbTransport:
    """Raw USB through pyusb/libusb.  The proven path on Linux."""

    name = "usb"

    def __init__(self, vid: int = VID, pid: int = PID) -> None:
        self.vid, self.pid = vid, pid
        self.firmware = "?"
        self._dev = None
        self._usb = None
        self._detached: list[int] = []
        self._ep_out, self._ep_in = EP_OUT, EP_IN

    def open(self) -> None:
        try:
            import usb.core
            import usb.util
        except ImportError:
            raise LcdError("pyusb is missing:  pip install pyusb") from None
        self._usb = usb
        try:
            dev = usb.core.find(idVendor=self.vid, idProduct=self.pid,
                                backend=_libusb_backend())
        except usb.core.NoBackendError:
            raise LcdError("no libusb found - Linux: install libusb-1.0 "
                           "(apt install libusb-1.0-0), else:  pip install libusb-package"
                           ) from None
        if dev is None:
            raise LcdError(f"no USB device {self.vid:04x}:{self.pid:04x} found")
        self.firmware = f"{dev.bcdDevice >> 8:x}.{dev.bcdDevice & 0xFF:02x}"
        self._dev = dev
        self._detached = []
        for intf in range(4):                       # kernel usbhid holds it on Linux
            try:
                if dev.is_kernel_driver_active(intf):
                    dev.detach_kernel_driver(intf)
                    self._detached.append(intf)
            except NotImplementedError:             # Windows / macOS
                break
            except usb.core.USBError as e:
                if getattr(e, "errno", None) == 13:
                    self.close()
                    raise _usb_error("opening the device", e) from e
                log.debug("interface %d: %s", intf, e)
        try:
            try:
                cfg = dev.get_active_configuration()
            except usb.core.USBError:
                cfg = None
            if cfg is None or cfg.bConfigurationValue != 1:
                dev.set_configuration(1)
                cfg = dev.get_active_configuration()
            usb.util.claim_interface(dev, 0)
        except usb.core.USBError as e:
            self.close()
            raise _usb_error("claiming the device", e) from e
        endpoints = [ep.bEndpointAddress for ep in cfg[(0, 0)]]
        self._ep_out = next((a for a in endpoints if not a & 0x80), EP_OUT)
        self._ep_in = next((a for a in endpoints if a & 0x80), EP_IN)
        log.debug("usb: firmware %s, OUT 0x%02x, IN 0x%02x",
                  self.firmware, self._ep_out, self._ep_in)

    def write(self, data: bytes, timeout_ms: int) -> int:
        try:
            return self._dev.write(self._ep_out, data, timeout=timeout_ms)
        except self._usb.core.USBError as e:
            raise LcdError(f"USB write failed: {e}") from e

    def read(self, length: int, timeout_ms: int) -> bytes:
        try:
            return bytes(self._dev.read(self._ep_in, length, timeout=timeout_ms))
        except self._usb.core.USBError as e:
            raise LcdError(f"USB read failed: {e}") from e

    def close(self) -> None:
        dev, usb = self._dev, self._usb
        self._dev = None
        if dev is None:
            return
        try:
            usb.util.release_interface(dev, 0)
        except Exception:
            pass
        for intf in self._detached:                 # hand usbhid its device back
            try:
                dev.attach_kernel_driver(intf)
            except Exception:
                pass
        usb.util.dispose_resources(dev)


def _libusb_backend():
    """libusb from the libusb-package wheel if installed (handy on Windows)."""
    try:
        import libusb_package
    except ImportError:
        return None
    return libusb_package.get_libusb1_backend()


class HidTransport:
    """HID output reports through hidapi.  Needs no driver change on Windows;
    verified there on a Trofeo Vision 1280x480 (PM 128, firmware 4.07)."""

    name = "hid"

    def __init__(self, vid: int = VID, pid: int = PID) -> None:
        self.vid, self.pid = vid, pid
        self.firmware = "?"
        self._dev = None

    def open(self) -> None:
        try:
            import hid
        except ImportError:
            raise LcdError("hidapi is missing:  pip install hidapi") from None
        try:
            if hasattr(hid, "device"):              # PyPI "hidapi" (cython-hidapi)
                dev = hid.device()
                dev.open(self.vid, self.pid)
                dev.set_nonblocking(0)
            else:                                   # PyPI "hid" (apmorton)
                dev = hid.Device(vid=self.vid, pid=self.pid)
                dev.nonblocking = False
        except Exception as e:
            raise LcdError(f"cannot open HID device {self.vid:04x}:{self.pid:04x}: {e}"
                           " (Linux: udev rule installed?)") from e
        for entry in hid.enumerate(self.vid, self.pid):
            release = entry.get("release_number")
            if release is not None:
                self.firmware = f"{release >> 8:x}.{release & 0xFF:02x}"
                break
        self._dev = dev

    def write(self, data: bytes, timeout_ms: int) -> int:
        try:
            sent = self._dev.write(b"\x00" + bytes(data))   # report id 0 first
        except Exception as e:
            raise LcdError(f"HID write failed: {e}") from e
        if sent < 0:
            raise LcdError("HID write failed")
        return sent

    def read(self, length: int, timeout_ms: int) -> bytes:
        try:
            return bytes(self._dev.read(length, timeout_ms))
        except Exception as e:
            raise LcdError(f"HID read failed: {e}") from e

    def close(self) -> None:
        dev, self._dev = self._dev, None
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass


TRANSPORTS = {"usb": UsbTransport, "hid": HidTransport}


# ===========================================================================
# The device
# ===========================================================================

@dataclass(frozen=True)
class DeviceInfo:
    pm: int
    sub: int
    fbl: int
    panel: Panel
    known: bool
    serial: str
    firmware: str

    def __str__(self) -> str:
        p = self.panel
        return (f"{p.width}x{p.height} {'JPEG' if p.jpeg else 'RGB565'}, "
                f"PM={self.pm} SUB={self.sub} FBL={self.fbl}, firmware {self.firmware}")


class ThermalrightLCD:
    """One 0416:5302 panel.  ``open()`` (or ``with``) handshakes, ``send()``
    shows a PIL image."""

    def __init__(self, backend: str = "usb", orientation: int | None = None,
                 fit: str = "cover", quality: int = DEFAULT_QUALITY,
                 transport=None) -> None:
        if orientation not in (None, 0, 90, 180, 270):
            raise ValueError("orientation must be 0, 90, 180 or 270")
        if not 1 <= quality <= 100:
            raise ValueError("quality must be 1..100")
        self.quality = quality              # JPEG panels only
        self.transport = transport or TRANSPORTS[backend]()
        self.orientation = orientation      # None: decided by the handshake
        self.fit = fit
        self.info: DeviceInfo | None = None
        self._last: bytes | None = None
        self._last_sent = 0.0

    # -- lifecycle --------------------------------------------------------
    def open(self) -> DeviceInfo:
        self.transport.open()
        try:
            self.info = self._handshake()
        except LcdError as e:
            self.transport.close()
            if self.transport.firmware == "4.07" and self.transport.name == "usb":
                raise LcdError(f"{e} - this is firmware 4.07, see 'Firmware 4.07' in "
                               "the README; --backend hid is worth a try") from e
            raise
        if self.orientation is None:
            self.orientation = 90 if self.info.panel.portrait_mounted else 0
        log.info("connected: %s", self.info)
        return self.info

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> ThermalrightLCD:
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _handshake(self) -> DeviceInfo:
        request = MAGIC + bytes(8) + b"\x01" + bytes(REPORT - 13)
        reply, problem = b"", ""
        for attempt in range(1, HANDSHAKE_ATTEMPTS + 1):
            try:
                time.sleep(0.05)
                self.transport.write(request, HANDSHAKE_TIMEOUT_MS)
                time.sleep(0.2)
                reply = self.transport.read(REPORT, HANDSHAKE_TIMEOUT_MS)
                if len(reply) >= 20 and reply[:4] == MAGIC and reply[12] == 0x01:
                    break
                problem = f"unexpected reply ({len(reply)} bytes: {reply[:16].hex(' ')})"
            except LcdError as e:
                problem = str(e)
            log.warning("handshake attempt %d/%d: %s", attempt, HANDSHAKE_ATTEMPTS, problem)
            if attempt < HANDSHAKE_ATTEMPTS:
                time.sleep(0.5)
        else:
            raise LcdError(f"handshake failed: {problem}")
        log.debug("handshake reply: %s", reply[:40].hex(" "))
        pm, sub = reply[5], reply[4]
        serial = reply[20:36].hex().upper() if len(reply) >= 36 and reply[16] == 0x10 else ""
        panel, fbl, known = panel_for(pm, sub)
        if not known:
            log.warning("PM=%d SUB=%d is not in the catalog - assuming %dx%d",
                        pm, sub, panel.width, panel.height)
        return DeviceInfo(pm, sub, fbl, panel, known, serial, self.transport.firmware)

    # -- frames -----------------------------------------------------------
    def _panel(self) -> Panel:
        if self.info is None:
            raise LcdError("not connected - call open() first")
        return self.info.panel

    @property
    def size(self) -> tuple[int, int]:
        """Image size that maps 1:1 onto the glass at the current orientation."""
        return canvas_size(self._panel(), self.orientation or 0)

    def render(self, image: Image.Image) -> bytes:
        """PIL image -> complete wire packet (fit, rotate, encode, header)."""
        panel = self._panel()
        frame = fit_image(image, self.size, self.fit)
        angle = wire_angle(panel, self.orientation or 0)
        if angle:
            frame = frame.transpose(_CW[angle])
        payload = (encode_jpeg(frame, self.quality) if panel.jpeg
                   else encode_rgb565(frame, panel.big_endian, panel.row_px))
        return build_packet(payload, panel.jpeg, panel.size)

    def send(self, image: Image.Image) -> None:
        self.send_packet(self.render(image))

    def send_packet(self, packet: bytes) -> None:
        """Write a packet from ``render()`` as a series of 512-byte writes
        (the firmware ignores a frame sent as one big transfer)."""
        for offset in range(0, len(packet), REPORT):
            chunk = packet[offset:offset + REPORT]
            if self.transport.write(chunk, WRITE_TIMEOUT_MS) < len(chunk):
                raise LcdError(f"short write at offset {offset}")
        time.sleep(FRAME_SETTLE_S)
        self._last, self._last_sent = packet, time.monotonic()

    def keepalive(self) -> None:
        """Re-send the last frame if it is due - call this often."""
        if self._last is not None and time.monotonic() - self._last_sent >= KEEPALIVE_S:
            self.send_packet(self._last)

    def hold(self, seconds: float | None = None) -> None:
        """Keep the last frame on the glass for *seconds* (None: forever)."""
        end = None if seconds is None else time.monotonic() + seconds
        while True:
            now = time.monotonic()
            if end is not None and now >= end:
                return
            due = self._last_sent + KEEPALIVE_S
            if self._last is not None and now >= due:
                self.send_packet(self._last)
                continue
            wake = due if self._last is not None else now + KEEPALIVE_S
            if end is not None:
                wake = min(wake, end)
            time.sleep(max(0.0, wake - now))


# ===========================================================================
# MJPEG stream input
# ===========================================================================

@dataclass(frozen=True)
class JpegFrame:
    """One JPEG cut out of a stream, with what its SOF header says."""
    data: bytes
    width: int = 0
    height: int = 0
    baseline: bool = False        # SOF0, what encoders write unless told otherwise
    components: int = 0           # 3 = colour (YCbCr)


_SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


class JpegSplitter:
    """Cuts complete JPEG images out of a byte stream.

    Works on an HTTP MJPEG stream (multipart/x-mixed-replace - the part
    boundaries and headers between the images are simply skipped) as well as
    on plain concatenated JPEGs (``ffmpeg ... -f mjpeg -``).  It walks the JPEG
    segment structure instead of searching for the FF D9 end marker, so an
    EXIF thumbnail inside a frame cannot cut it short.
    """

    MAX_FRAME = 16 << 20

    def __init__(self, read) -> None:
        self._read = read             # read(n) -> bytes, b"" at the end
        self._buf = bytearray()

    def _more(self) -> None:
        chunk = self._read(1 << 16)
        if not chunk:
            raise EOFError("stream ended")
        self._buf += chunk            # in place: aliases of _buf stay valid
        if len(self._buf) > self.MAX_FRAME:
            raise ValueError("no complete JPEG within 16 MB - not an MJPEG stream?")

    def _need(self, size: int) -> None:
        while len(self._buf) < size:
            self._more()

    def next(self) -> JpegFrame:
        """The next complete JPEG; raises EOFError at the end of the stream."""
        buf = self._buf
        while True:
            start = buf.find(b"\xff\xd8")
            if start < 0:
                del buf[:max(0, len(buf) - 1)]        # keep a possible trailing FF
                self._more()
                continue
            del buf[:start]
            frame = self._scan()
            if frame is not None:
                return frame
            log.debug("stream: broken JPEG skipped")
            del buf[:2]                                # resync at the next SOI

    def _scan(self) -> JpegFrame | None:
        """Parse the JPEG at the start of the buffer, None if it is broken."""
        buf, pos, info = self._buf, 2, {}
        while True:
            self._need(pos + 2)
            if buf[pos] != 0xFF:
                return None
            marker = buf[pos + 1]
            if marker == 0xFF:                         # fill byte
                pos += 1
            elif marker == 0xD9:                       # EOI
                data = bytes(buf[:pos + 2])
                del buf[:pos + 2]
                return JpegFrame(data, **info)
            elif 0xD0 <= marker <= 0xD7 or marker == 0x01:
                pos += 2
            elif marker == 0xD8:                       # a new SOI: this one was cut off
                return None
            else:
                self._need(pos + 4)
                length = (buf[pos + 2] << 8) | buf[pos + 3]
                if length < 2:
                    return None
                if marker in _SOF_MARKERS:
                    self._need(pos + 10)
                    info = dict(height=(buf[pos + 5] << 8) | buf[pos + 6],
                                width=(buf[pos + 7] << 8) | buf[pos + 8],
                                components=buf[pos + 9], baseline=marker == 0xC0)
                pos += 2 + length
                if marker == 0xDA:                     # scan data runs to the next marker
                    pos = self._skip_scan_data(pos)

    def _skip_scan_data(self, pos: int) -> int:
        buf = self._buf
        while True:
            idx = buf.find(b"\xff", pos)
            if idx < 0 or idx + 1 >= len(buf):
                pos = len(buf) if idx < 0 else idx
                self._more()
                continue
            nxt = buf[idx + 1]
            if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:     # stuffed byte / restart marker
                pos = idx + 2
            elif nxt == 0xFF:                          # fill bytes before a marker
                pos = idx + 1
            else:
                return idx


class StreamError(Exception):
    """The stream source failed before it delivered a single frame."""


class StreamReader:
    """Reads an MJPEG source in a background thread and keeps only the newest
    frame, so a source faster than the panel never builds up a delay.

    *source* is an http(s) URL or ``-`` for concatenated JPEGs on stdin.  A URL
    that worked once is reconnected forever (every 2 s); one that never
    delivered a frame, or the end of stdin, stops the reader.
    """

    def __init__(self, source: str) -> None:
        self.source = source
        self.frames = 0                    # frames received so far
        self.error: str | None = None      # set when the source never worked
        self.ended = False                 # stdin is exhausted
        self._latest: JpegFrame | None = None
        self._cond = threading.Condition()
        threading.Thread(target=self._run, name="trlcd-stream", daemon=True).start()

    def _open(self):
        if self.source == "-":
            stdin = sys.stdin.buffer
            return None, getattr(stdin, "read1", stdin.read)
        request = urllib.request.Request(self.source, headers={"User-Agent": "trlcd"})
        response = urllib.request.urlopen(request, timeout=10)
        log.info("stream: connected to %s (%s)", self.source,
                 response.headers.get("Content-Type", "no content type"))
        return response, getattr(response, "read1", response.read)

    def _run(self) -> None:
        while True:
            response = None
            try:
                response, read = self._open()
                splitter = JpegSplitter(read)
                while True:
                    frame = splitter.next()
                    with self._cond:
                        self._latest = frame
                        self.frames += 1
                        self._cond.notify_all()
            except EOFError:
                problem = "stream ended" if self.frames else "no JPEG frames in the stream"
            except (OSError, ValueError) as e:     # URLError, timeouts, garbage
                problem = str(e) or type(e).__name__
            finally:
                if response is not None:
                    response.close()
            if not self.frames or self.source == "-":
                with self._cond:
                    if self.frames:
                        self.ended = True
                    else:
                        self.error = f"{self.source}: {problem}"
                    self._cond.notify_all()
                return
            log.warning("stream: %s - reconnecting in 2 s", problem)
            time.sleep(2)

    def wait(self, known: int, timeout: float) -> tuple[int, JpegFrame | None]:
        """``(frame count, newest frame)`` once more than *known* frames have
        arrived, or after *timeout* seconds."""
        with self._cond:
            self._cond.wait_for(
                lambda: self.frames != known or self.error or self.ended, timeout)
            return self.frames, self._latest


def passthrough_blocker(lcd: ThermalrightLCD, frame: JpegFrame) -> str | None:
    """Why *frame* cannot go to the panel byte for byte - None if it can."""
    panel = lcd._panel()
    if not panel.jpeg:
        return "panel takes RGB565"
    angle = wire_angle(panel, lcd.orientation or 0)
    if angle:
        return f"the orientation needs a {angle} deg turn"
    if (frame.width, frame.height) != lcd.size:
        return f"panel wants {lcd.size[0]}x{lcd.size[1]}"
    if not frame.baseline or frame.components != 3:
        return "not a baseline colour JPEG"
    if len(frame.data) > MAX_JPEG_BYTES:
        return f"frame over {MAX_JPEG_BYTES // 1000} KB"
    return None


def stream_packet(lcd: ThermalrightLCD, frame: JpegFrame,
                  reencode: bool = False) -> tuple[str, bytes]:
    """``(how, wire packet)`` for a stream frame: the JPEG unchanged when the
    panel can take it as it is (no CPU cost), else decoded and re-rendered."""
    reason = "--reencode" if reencode else passthrough_blocker(lcd, frame)
    if reason is None:
        return "passed through unchanged", build_packet(frame.data, True, lcd._panel().size)
    with Image.open(io.BytesIO(frame.data)) as img:
        img.draft("RGB", lcd.size)       # big sources: decode at 1/2, 1/4, 1/8 size
        return f"re-encoded: {reason}", lcd.render(img)


def _stream(lcd: ThermalrightLCD, reader: StreamReader, reencode: bool) -> None:
    """Show the newest frame of *reader* until the source ends (stdin only)."""
    known, how_before = 0, None
    stat_t, stat_in, stat_out = time.monotonic(), reader.frames, 0
    while True:
        count, frame = reader.wait(known, 0.25)
        if reader.error:
            raise StreamError(reader.error)
        if count != known and frame is not None:
            known = count
            try:
                how, packet = stream_packet(lcd, frame, reencode)
            except (OSError, ValueError) as e:      # undecodable frame: skip it
                log.warning("stream: frame skipped: %s", e)
                continue
            if how != how_before:
                print(f"stream: {frame.width}x{frame.height} JPEG, {how}")
                how_before = how
            lcd.send_packet(packet)
            stat_out += 1
        elif reader.ended:
            return
        else:
            lcd.keepalive()                          # source paused: hold the picture
        now = time.monotonic()
        if now - stat_t >= 5:
            log.info("stream: %.1f fps in, %.1f fps shown",
                     (reader.frames - stat_in) / (now - stat_t), stat_out / (now - stat_t))
            stat_t, stat_in, stat_out = now, reader.frames, 0


# ===========================================================================
# Command line
# ===========================================================================

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff"}


class UsageError(Exception):
    """Bad command line input - reported, never retried."""


def _expand(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files += sorted(p for p in path.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)
        elif path.is_file():
            files.append(path)
        else:
            raise UsageError(f"not found: {path}")
    if not files:
        raise UsageError("no images found")
    return files


def _load(lcd: ThermalrightLCD, path: Path) -> list[tuple[bytes, float | None]]:
    """Rendered packets of one file: ``[(packet, seconds or None for a still)]``."""
    with Image.open(path) as img:
        if getattr(img, "is_animated", False):
            return [(lcd.render(frame), (frame.info.get("duration") or 100) / 1000)
                    for frame in ImageSequence.Iterator(img)]
        img.load()
        return [(lcd.render(ImageOps.exif_transpose(img)), None)]


def _show(lcd: ThermalrightLCD, files: list[Path], args: argparse.Namespace) -> None:
    """Play *files* (stills for ``--interval`` s, animations once) in a loop."""
    while True:
        shown = 0
        for path in files:
            try:
                frames = _load(lcd, path)
            except (OSError, ValueError) as e:
                log.warning("skipping %s: %s", path, e)
                continue
            shown += 1
            if frames[0][1] is None:                        # still image
                log.info("showing %s", path)
                lcd.send_packet(frames[0][0])
                if len(files) > 1:
                    lcd.hold(args.interval)
            else:                                           # animation, one pass
                log.info("playing %s (%d frames)", path, len(frames))
                for packet, seconds in frames:
                    started = time.monotonic()
                    lcd.send_packet(packet)
                    time.sleep(max(0.0, seconds - (time.monotonic() - started)))
        if not shown:
            raise UsageError("none of the images could be read")
        if args.once:
            return
        if len(files) == 1 and frames[0][1] is None:
            lcd.hold()                                      # a single still: until Ctrl+C


def _watch(lcd: ThermalrightLCD, path: Path) -> None:
    """Show *path* and re-send it whenever the file changes (until Ctrl+C)."""
    stamp = None
    while True:
        try:
            st = path.stat()
            current = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            current = None
        if current is not None and current != stamp:
            try:
                lcd.send_packet(_load(lcd, path)[0][0])
                stamp = current
                log.info("updated from %s", path)
            except (OSError, ValueError) as e:              # half-written file
                log.debug("cannot read %s yet: %s", path, e)
        lcd.hold(0.1)


def _font(draw: ImageDraw.ImageDraw, text: str, px: int, max_width: int):
    """Default font at *px* pixels, shrunk until *text* fits *max_width*."""
    while True:
        try:
            font = ImageFont.load_default(size=px)          # Pillow >= 10.1
        except TypeError:
            return ImageFont.load_default()                 # fixed-size bitmap font
        box = draw.textbbox((0, 0), text, font=font)
        if box[2] - box[0] <= max_width or px <= 8:
            return font
        px -= 2


def test_pattern(size: tuple[int, int], label: str) -> Image.Image:
    """Colour bars, an arrow + 'TOP' and a red border - to check orientation."""
    w, h = size
    short = min(w, h)
    img = Image.new("RGB", size, (0, 0, 0))
    draw = ImageDraw.Draw(img)
    bars = [(255, 255, 255), (255, 255, 0), (0, 255, 255), (0, 255, 0),
            (255, 0, 255), (255, 0, 0), (0, 0, 255), (40, 40, 40)]
    for i, colour in enumerate(bars):
        draw.rectangle([i * w // 8, h // 2, (i + 1) * w // 8 - 1, h - 1], fill=colour)
    tip, side = max(8, h // 20), max(8, short // 10)
    draw.polygon([(w // 2, tip), (w // 2 - side, tip + side), (w // 2 + side, tip + side)],
                 fill=(255, 255, 255))
    for text, y, px in (("TOP", tip + side + 4, max(12, short // 7)),
                        (label, h // 2 - max(10, short // 16) - 8, max(10, short // 16))):
        font = _font(draw, text, px, w - 8)
        box = draw.textbbox((0, 0), text, font=font)
        draw.text(((w - (box[2] - box[0])) // 2, y), text, fill=(255, 255, 255), font=font)
    draw.rectangle([0, 0, w - 1, h - 1], outline=(255, 0, 0), width=max(2, short // 80))
    return img


def _print_info(lcd: ThermalrightLCD) -> None:
    info = lcd.info
    assert info is not None
    p = info.panel
    w, h = lcd.size
    print(f"device      : {VID:04x}:{PID:04x}, firmware {info.firmware}, "
          f"backend {lcd.transport.name}")
    print(f"PM / SUB    : {info.pm} / {info.sub}   (FBL {info.fbl}"
          f"{'' if info.known else ', NOT in catalog - resolution guessed'})")
    print(f"panel       : {p.width}x{p.height}, {'JPEG' if p.jpeg else 'RGB565'}"
          f"{', portrait-mounted' if p.portrait_mounted else ''}")
    print(f"orientation : {lcd.orientation} deg -> images are fitted to {w}x{h}")
    if info.serial:
        print(f"serial      : {info.serial}")


def _quality(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 100:
        raise argparse.ArgumentTypeError("must be between 1 and 100")
    return value


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-b", "--backend", choices=sorted(TRANSPORTS), default="usb",
                        help="usb = pyusb/libusb (default), hid = hidapi")
    common.add_argument("-r", "--rotate", type=int, choices=(0, 90, 180, 270),
                        help="display orientation (default: 0, or 90 for "
                             "portrait-mounted panels)")
    common.add_argument("--fit", choices=("cover", "contain", "stretch"), default="cover",
                        help="cover = fill and crop (default), contain = letterbox, "
                             "stretch = distort")
    common.add_argument("-q", "--quality", type=_quality, default=DEFAULT_QUALITY,
                        metavar="1-100",
                        help=f"JPEG quality for JPEG panels (default {DEFAULT_QUALITY}); "
                             "lower = smaller frames = more fps for detailed images")
    common.add_argument("-v", "--verbose", action="count", default=0,
                        help="-v progress, -vv debug")

    parser = argparse.ArgumentParser(
        prog="trlcd", description="Stream images to a Thermalright LCD (USB 0416:5302).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("info", parents=[common], help="handshake and show what the panel reports")
    sub.add_parser("test", parents=[common], help="show a test pattern (Ctrl+C to stop)")
    show = sub.add_parser("show", parents=[common],
                          help="show images / animated GIFs / folders (Ctrl+C to stop)")
    show.add_argument("paths", nargs="+", type=Path, help="image files or folders")
    show.add_argument("-i", "--interval", type=float, default=5.0,
                      help="seconds per still image in a playlist (default 5)")
    show.add_argument("--once", action="store_true",
                      help="play the list once and exit (the panel shows its logo "
                           "again a few seconds later)")
    show.add_argument("--watch", action="store_true",
                      help="re-send the (single) image whenever the file changes")
    stream = sub.add_parser("stream", parents=[common],
                            help="show an MJPEG stream, always its newest frame (Ctrl+C to stop)")
    stream.add_argument("source", help="http(s):// URL of an MJPEG stream, or - for "
                                       "concatenated JPEGs on stdin (ffmpeg ... -f mjpeg -)")
    stream.add_argument("--reencode", action="store_true",
                        help="always decode and re-encode, never pass frames through unchanged")
    return parser


def _run(lcd: ThermalrightLCD, args: argparse.Namespace, files: list[Path],
         reader: StreamReader | None) -> None:
    if args.command == "test":
        info = lcd.info
        assert info is not None
        w, h = lcd.size
        lcd.send(test_pattern((w, h), f"{w}x{h}  PM {info.pm}  rot {lcd.orientation}"))
        lcd.hold()
    elif reader is not None:
        _stream(lcd, reader, args.reencode)
    elif args.watch:
        _watch(lcd, files[0])
    else:
        _show(lcd, files, args)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose > 1 else
                        logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    connected = False
    try:
        files: list[Path] = []
        if args.command == "show":
            files = _expand(args.paths)
            if args.watch and len(files) != 1:
                raise UsageError("--watch takes exactly one image file")
        reader = None
        if args.command == "stream":
            if args.source != "-" and not args.source.lower().startswith(("http://", "https://")):
                raise UsageError("the stream source must be an http(s):// URL or -")
            reader = StreamReader(args.source)     # survives panel reconnects
        while True:
            try:
                with ThermalrightLCD(args.backend, args.rotate, args.fit,
                                     args.quality) as lcd:
                    if not connected:
                        _print_info(lcd)
                    connected = True
                    if args.command != "info":
                        _run(lcd, args, files, reader)
                    return 0
            except LcdError as e:
                if not connected:                    # never got going: give up
                    raise
                log.warning("%s - reconnecting in 2 s", e)
                time.sleep(2)
    except (LcdError, UsageError, StreamError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
