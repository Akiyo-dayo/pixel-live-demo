#!/usr/bin/env python3
"""Persistent v4l2loopback feeder (640x480 YUYV — Android Emulator native webcam size).

Supports two input paths without ever closing /dev/video0:
1. Low-latency local TCP binary frame socket (127.0.0.1:18555) fed directly by FastAPI
   /ws/camera (browser window crop stream or local draggable desktop overlay widget).
2. Legacy static file hot-swap (/opt/pixel-demo/camera/current.png) for uploaded QR images.
"""
from __future__ import annotations

import io
import os
import socket
import struct
import subprocess
import threading
import time
from typing import Optional

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

BASE_DIR = os.environ.get("PIXEL_DEMO_DIR", "/opt/pixel-demo")
IMG_PATH = os.environ.get("CAMERA_IMG_PATH", os.path.join(BASE_DIR, "camera", "current.png"))
FEED_HOST = os.environ.get("CAMERA_FEED_HOST", "127.0.0.1")
FEED_PORT = int(os.environ.get("CAMERA_FEED_PORT", "18555"))
VIDEO_DEV = os.environ.get("CAMERA_VIDEO_DEV", "/dev/video0")
W, H = 640, 480
PORTRAIT_W = 360  # Android portrait Camera2 viewfinder crops left 360x480 of 640x480 feed
FPS = int(os.environ.get("CAMERA_FPS", "15"))

# Binary frame flag bitmask:
# bits 0..1: fit_mode (0=qr_center, 1=fill_portrait, 2=full_frame)
# bit 2: enhance_qr (high-contrast grayscale + sharpen)
# bit 3: invert (invert colors for dark-mode QR codes)
FIT_MODE_TO_CODE = {"qr_center": 0, "fill_portrait": 1, "full_frame": 2}
CODE_TO_FIT_MODE = {v: k for k, v in FIT_MODE_TO_CODE.items()}
FLAG_ENHANCE_QR = 0x04
FLAG_INVERT = 0x08


def pack_frame_flags(fit_mode: str = "qr_center", enhance_qr: bool = False, invert: bool = False) -> int:
    flags = FIT_MODE_TO_CODE.get(fit_mode, 0) & 0x03
    if enhance_qr:
        flags |= FLAG_ENHANCE_QR
    if invert:
        flags |= FLAG_INVERT
    return flags


def unpack_frame_flags(flags: int) -> tuple[str, bool, bool]:
    fit_mode = CODE_TO_FIT_MODE.get(flags & 0x03, "qr_center")
    enhance_qr = bool(flags & FLAG_ENHANCE_QR)
    invert = bool(flags & FLAG_INVERT)
    return fit_mode, enhance_qr, invert


def compose_camera_image(
    im: Image.Image,
    fit_mode: str = "qr_center",
    enhance_qr: bool = False,
    invert: bool = False,
) -> Image.Image:
    """Adapt an arbitrary image/crop into the 640x480 Android Emulator webcam canvas."""
    im = im.convert("RGB")
    if invert:
        im = ImageOps.invert(im)
    if enhance_qr:
        # Boost contrast & sharpen for fast QR scanning even from glossy/dim screen captures
        gray = ImageOps.autocontrast(im.convert("L"), cutoff=2)
        gray = ImageEnhance.Contrast(gray).enhance(1.8)
        gray = gray.filter(ImageFilter.SHARPEN)
        im = gray.convert("RGB")

    canvas = Image.new("RGB", (W, H), (255, 255, 255))
    if fit_mode == "fill_portrait":
        fitted = ImageOps.contain(im, (PORTRAIT_W - 12, H - 12), Image.Resampling.BILINEAR)
        x = max(0, (PORTRAIT_W - fitted.width) // 2)
        y = max(0, (H - fitted.height) // 2)
        canvas.paste(fitted, (x, y))
    elif fit_mode == "full_frame":
        fitted = ImageOps.contain(im, (W, H), Image.Resampling.BILINEAR)
        x = max(0, (W - fitted.width) // 2)
        y = max(0, (H - fitted.height) // 2)
        canvas.paste(fitted, (x, y))
    else:
        # qr_center: centered inside [0..360, 0..480] with clean white quiet-zone borders
        fitted = ImageOps.contain(im, (280, 280), Image.Resampling.LANCZOS)
        x = max(0, (PORTRAIT_W - fitted.width) // 2)
        y = max(0, (H - fitted.height) // 2)
        canvas.paste(fitted, (x, y))
    return canvas


def compose_camera_frame_bytes(
    raw_image_bytes: bytes,
    fit_mode: str = "qr_center",
    enhance_qr: bool = False,
    invert: bool = False,
) -> Optional[bytes]:
    try:
        im = Image.open(io.BytesIO(raw_image_bytes))
        canvas = compose_camera_image(im, fit_mode=fit_mode, enhance_qr=enhance_qr, invert=invert)
        return canvas.tobytes()
    except Exception:
        return None


def load_frame(path: str) -> bytes:
    try:
        im = Image.open(path)
        return compose_camera_image(im, fit_mode="qr_center").tobytes()
    except Exception:
        return Image.new("RGB", (W, H), (255, 255, 255)).tobytes()


class FrameStore:
    def __init__(self, initial_frame: bytes) -> None:
        self._lock = threading.Lock()
        self._frame = initial_frame
        self._last_live_ts = 0.0

    def set_live_frame(self, rgb_bytes: bytes) -> None:
        if len(rgb_bytes) != W * H * 3:
            return
        with self._lock:
            self._frame = rgb_bytes
            self._last_live_ts = time.monotonic()

    def set_file_frame(self, rgb_bytes: bytes) -> None:
        if len(rgb_bytes) != W * H * 3:
            return
        with self._lock:
            self._frame = rgb_bytes

    def get(self) -> bytes:
        with self._lock:
            return self._frame


def _recv_exact(conn: socket.socket, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _handle_client(conn: socket.socket, store: FrameStore) -> None:
    try:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        while True:
            hdr = _recv_exact(conn, 5)
            if not hdr:
                break
            length, flags = struct.unpack("!IB", hdr)
            if length == 0 or length > 8 * 1024 * 1024:
                break
            payload = _recv_exact(conn, length)
            if not payload:
                break
            fit_mode, enhance_qr, invert = unpack_frame_flags(flags)
            rgb = compose_camera_frame_bytes(
                payload, fit_mode=fit_mode, enhance_qr=enhance_qr, invert=invert
            )
            if rgb:
                store.set_live_frame(rgb)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def start_tcp_receiver(store: FrameStore, host: str = FEED_HOST, port: int = FEED_PORT) -> threading.Thread:
    def _serve() -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port))
        srv.listen(8)
        while True:
            try:
                conn, _ = srv.accept()
                threading.Thread(target=_handle_client, args=(conn, store), daemon=True).start()
            except Exception:
                time.sleep(0.2)

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    return t


def main():
    store = FrameStore(load_frame(IMG_PATH))
    start_tcp_receiver(store, FEED_HOST, FEED_PORT)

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
        VIDEO_DEV,
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    last_mtime = -1.0
    interval = 1.0 / max(1, FPS)
    next_tick = time.monotonic()
    while True:
        if proc.poll() is not None:
            raise SystemExit(f"ffmpeg exited with {proc.returncode}")
        try:
            mt = os.path.getmtime(IMG_PATH)
            if mt != last_mtime:
                new_frame = load_frame(IMG_PATH)
                if new_frame:
                    store.set_file_frame(new_frame)
                    last_mtime = mt
        except OSError:
            pass
        try:
            proc.stdin.write(store.get())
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
