#!/usr/bin/env python3
"""Test MJPEG server: serves the 1-N counter from demo_counter.py as a stream.

    python demo_mjpeg_server.py                          # http://127.0.0.1:8080/
    python trlcd.py stream http://127.0.0.1:8080/ -r 180  # in a second terminal

With ``--rotate 180`` the frames are rendered upside down, so a panel mounted
like the Trofeo Vision can take them unchanged:  trlcd.py stream URL -r 0
Also handy as a template for the real producer: it is just
``multipart/x-mixed-replace`` with one ``image/jpeg`` part per frame.
"""
from __future__ import annotations

import argparse
import io
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from demo_counter import frame

BOUNDARY = "frame"


def render_frames(args: argparse.Namespace) -> list[bytes]:
    width, height = (int(v) for v in args.size.lower().split("x"))
    out = []
    for n in range(1, args.count + 1):
        img = frame(n, args.count, args.fps, (width, height))
        if args.rotate:
            img = img.rotate(-args.rotate, expand=True)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=args.quality)   # Pillow default: baseline 4:2:0
        out.append(buf.getvalue())
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--count", type=int, default=30, help="count from 1 to N")
    ap.add_argument("--size", default="1280x480", help="frame size WxH (default 1280x480)")
    ap.add_argument("--rotate", type=int, choices=(0, 90, 180, 270), default=0,
                    help="turn the frames clockwise before encoding")
    ap.add_argument("--quality", type=int, default=85)
    args = ap.parse_args()
    frames = render_frames(args)
    period = 1.0 / args.fps

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            due, i = time.perf_counter(), 0
            try:
                while True:
                    jpeg = frames[i % len(frames)]
                    self.wfile.write(f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                                     f"Content-Length: {len(jpeg)}\r\n\r\n".encode() + jpeg + b"\r\n")
                    self.wfile.flush()
                    i += 1
                    due += period
                    time.sleep(max(0.0, due - time.perf_counter()))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, fmt: str, *a) -> None:
            print(f"{self.client_address[0]}: {fmt % a}")

    avg = sum(map(len, frames)) // len(frames) // 1024
    print(f"serving {len(frames)} frames ({args.size}, ~{avg} KB, rotate {args.rotate}) "
          f"at {args.fps:g} fps on http://{args.host}:{args.port}/  - Ctrl+C to stop")
    try:
        ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
