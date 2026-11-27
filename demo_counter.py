#!/usr/bin/env python3
"""Animation test: the numbers 1-20 in a loop at 20 fps (one round per second).

    python demo_counter.py -b hid -r 180              # until Ctrl+C
    python demo_counter.py -b hid -r 180 --seconds 10 --fps 60 --count 60 -q 80

The frames are rendered once up front, so what you see is the transport's
frame rate, not Pillow's.  Once a second it prints the rate actually reached.
"""
from __future__ import annotations

import argparse
import sys
import time

from PIL import Image, ImageDraw, ImageFont

import trlcd


def _font(px: int):
    for name in ("DejaVuSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=px)      # Pillow >= 10.1
    except TypeError:
        return ImageFont.load_default()


def frame(number: int, count: int, fps: float, size: tuple[int, int]) -> Image.Image:
    """Big centred number, a progress bar and a dot that moves one step per frame."""
    w, h = size
    img = Image.new("RGB", size, (10, 10, 30))
    draw = ImageDraw.Draw(img)
    text = str(number)
    font = _font(int(min(h * 0.7, w * 0.45)))
    box = draw.textbbox((0, 0), text, font=font)
    draw.text(((w - box[2] - box[0]) // 2, (h - box[3] - box[1]) // 2 - h // 20),
              text, fill=(255, 255, 255), font=font)
    bar_h = max(6, h // 24)
    draw.rectangle([0, h - bar_h, w * number // count - 1, h - 1], fill=(0, 200, 255))
    dot = max(6, h // 20)
    x = (w - dot) * (number - 1) // max(1, count - 1)
    draw.ellipse([x, h // 12, x + dot, h // 12 + dot], fill=(255, 80, 80))
    small = _font(max(12, h // 14))
    draw.text((8, 6), f"{fps:g} fps", fill=(160, 160, 160), font=small)
    return img


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-b", "--backend", choices=sorted(trlcd.TRANSPORTS), default="usb")
    ap.add_argument("-r", "--rotate", type=int, choices=(0, 90, 180, 270))
    ap.add_argument("-q", "--quality", type=trlcd._quality, default=trlcd.DEFAULT_QUALITY,
                    metavar="1-100", help="JPEG quality (JPEG panels only)")
    ap.add_argument("--fps", type=float, default=20.0)
    ap.add_argument("--count", type=int, default=20, help="count from 1 to N (default 20)")
    ap.add_argument("--seconds", type=float, default=0, help="stop after N s (0 = Ctrl+C)")
    args = ap.parse_args()

    try:
        with trlcd.ThermalrightLCD(args.backend, args.rotate, quality=args.quality) as lcd:
            print(f"{lcd.info}, orientation {lcd.orientation}")
            packets = [lcd.render(frame(n, args.count, args.fps, lcd.size))
                       for n in range(1, args.count + 1)]
            print(f"{len(packets)} frames, {sum(map(len, packets)) // len(packets) // 1024} KB "
                  f"each on average - sending at {args.fps:g} fps, Ctrl+C to stop")
            period = 1.0 / args.fps
            start = next_due = time.perf_counter()
            stat_t, stat_n, stat_send, late, i = start, 0, 0.0, 0, 0
            while not args.seconds or time.perf_counter() - start < args.seconds:
                t0 = time.perf_counter()
                lcd.send_packet(packets[i % len(packets)])
                stat_send += time.perf_counter() - t0
                stat_n, i = stat_n + 1, i + 1
                next_due += period
                now = time.perf_counter()
                if now > next_due:                  # too slow: don't try to catch up
                    late += 1
                    next_due = now
                else:
                    time.sleep(next_due - now)
                if now - stat_t >= 1.0:
                    print(f"{stat_n / (now - stat_t):5.1f} fps reached, "
                          f"send {1000 * stat_send / stat_n:4.1f} ms/frame, late frames {late}")
                    stat_t, stat_n, stat_send, late = now, 0, 0.0, 0
    except trlcd.LcdError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
