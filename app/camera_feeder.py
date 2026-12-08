#!/usr/bin/env python3
"""Persistent v4l2loopback feeder (640x480 YUYV — Android Emulator native webcam size)
that hot-swaps /opt/pixel-demo/camera/current.png without closing /dev/video0."""
import os
import subprocess
import time
from PIL import Image, ImageOps

IMG_PATH = "/opt/pixel-demo/camera/current.png"
W, H = 640, 480
FPS = 15


def load_frame(path: str) -> bytes:
    try:
        im = Image.open(path).convert("RGB")
    except Exception:
        im = Image.new("RGB", (W, H), (255, 255, 255))
    # Android portrait Camera2 viewfinder crops the left 360x480 region of the 640x480 webcam feed.
    # Place a 240x240 image centered inside [0..360, 0..480] -> (x=60, y=120) so all 3 QR finder
    # squares sit dead-center with wide white quiet-zone borders on every side.
    im = ImageOps.contain(im, (240, 240), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (W, H), (255, 255, 255))
    x = max(0, (360 - im.width) // 2)
    y = max(0, (H - im.height) // 2)
    canvas.paste(im, (x, y))
    return canvas.tobytes()


def main():
    cmd = [
        "/usr/bin/ffmpeg",
        "-nostdin",
        "-loglevel",
        "warning",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{W}x{H}",
        "-r",
        str(FPS),
        "-i",
        "pipe:0",
        "-pix_fmt",
        "yuyv422",
        "-f",
        "v4l2",
        "/dev/video0",
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    last_mtime = -1.0
    frame = load_frame(IMG_PATH)
    interval = 1.0 / FPS
    next_tick = time.monotonic()
    while True:
        if proc.poll() is not None:
            raise SystemExit(f"ffmpeg exited with {proc.returncode}")
        try:
            mt = os.path.getmtime(IMG_PATH)
            if mt != last_mtime:
                new_frame = load_frame(IMG_PATH)
                if new_frame:
                    frame = new_frame
                    last_mtime = mt
        except OSError:
            pass
        try:
            proc.stdin.write(frame)
            proc.stdin.flush()
        except BrokenPipeError:
            raise SystemExit(1)
        next_tick += interval
        sleep_s = next_tick - time.monotonic()
        if sleep_s > 0:
            time.sleep(sleep_s)
        else:
            next_tick = time.monotonic()


if __name__ == "__main__":
    main()
