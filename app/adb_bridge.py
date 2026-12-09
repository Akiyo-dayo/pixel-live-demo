"""ADB + Native Android Emulator gRPC (127.0.0.1:8554) bridge for ultra-fast framebuffer streaming,
real-time capacitive touch/mouse input, and live device telemetry."""
from __future__ import annotations

import asyncio
import io
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image

PROTO_DIR = "/opt/pixel-demo/app/proto"
if PROTO_DIR not in sys.path and Path(PROTO_DIR).exists():
    sys.path.insert(0, PROTO_DIR)

try:
    import grpc
    from google.protobuf import empty_pb2
    import emulator_controller_pb2 as emu_pb
    import emulator_controller_pb2_grpc as emu_rpc
    GRPC_AVAILABLE = True
except Exception:
    grpc = None
    empty_pb2 = None
    emu_pb = None
    emu_rpc = None
    GRPC_AVAILABLE = False

ADB_BIN = os.environ.get("ADB_BIN", "/opt/android-sdk/platform-tools/adb")
SERIAL = os.environ.get("ANDROID_SERIAL", "emulator-5554")
GRPC_TARGET = os.environ.get("EMULATOR_GRPC_TARGET", "127.0.0.1:8554")

DEVICE_W = 1080
DEVICE_H = 2400
_screen_size_lock = threading.Lock()
_screen_size_cache: Tuple[int, int, float] = (DEVICE_W, DEVICE_H, 0.0)


def get_screen_size(refresh: bool = False) -> Tuple[int, int]:
    """Dynamically query active Android display size (Override > Physical) with short TTL cache."""
    global _screen_size_cache, DEVICE_W, DEVICE_H
    now = time.monotonic()
    with _screen_size_lock:
        w, h, ts = _screen_size_cache
        if not refresh and (now - ts) < 5.0:
            return w, h

    try:
        rc, out, _ = _adb_run(["shell", "wm", "size"], timeout=3.0)
        if rc == 0 and out:
            override_m = re.search(r"Override size:\s*(\d+)x(\d+)", out)
            phys_m = re.search(r"Physical size:\s*(\d+)x(\d+)", out)
            m = override_m or phys_m
            if m:
                nw, nh = int(m.group(1)), int(m.group(2))
                if nw >= 320 and nh >= 480:
                    with _screen_size_lock:
                        _screen_size_cache = (nw, nh, now)
                        DEVICE_W, DEVICE_H = nw, nh
                    return nw, nh
    except Exception:
        pass

    with _screen_size_lock:
        w, h, _ = _screen_size_cache
        _screen_size_cache = (w, h, now)
        return w, h


def invalidate_screen_size_cache() -> None:
    global _screen_size_cache
    with _screen_size_lock:
        w, h, _ = _screen_size_cache
        _screen_size_cache = (w, h, 0.0)

KEYCODE_MAP = {
    "home": 3,
    "back": 4,
    "call": 5,
    "endcall": 6,
    "volume_up": 24,
    "volume_down": 25,
    "power": 26,
    "camera": 27,
    "enter": 66,
    "del": 67,
    "backspace": 67,
    "tab": 61,
    "escape": 111,
    "recents": 187,
    "app_switch": 187,
}

APP_SHORTCUTS = {
    "playstore": ("com.android.vending", None),
    "messages": ("com.google.android.apps.messaging", None),
    "camera": ("com.android.camera2", None),
    "settings": ("com.android.settings", "com.android.settings.Settings"),
    "chrome": ("com.android.chrome", None),
    "phone": ("com.google.android.dialer", None),
    "authenticator": ("com.google.android.apps.authenticator2", None),
}

_grpc_lock = threading.Lock()
_grpc_channel = None
_grpc_stub = None


def _get_stub():
    global _grpc_channel, _grpc_stub
    if not GRPC_AVAILABLE:
        return None
    with _grpc_lock:
        if _grpc_stub is None:
            _grpc_channel = grpc.insecure_channel(
                GRPC_TARGET,
                options=[
                    ("grpc.max_receive_message_length", 32 * 1024 * 1024),
                    ("grpc.keepalive_time_ms", 15000),
                    ("grpc.keepalive_timeout_ms", 5000),
                ],
            )
            _grpc_stub = emu_rpc.EmulatorControllerStub(_grpc_channel)
        return _grpc_stub


def _reset_stub():
    global _grpc_channel, _grpc_stub
    with _grpc_lock:
        if _grpc_channel is not None:
            try:
                _grpc_channel.close()
            except Exception:
                pass
        _grpc_channel = None
        _grpc_stub = None


def _adb_run(args: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            [ADB_BIN, "-s", SERIAL] + args,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return p.returncode, p.stdout, p.stderr
    except Exception as ex:
        return 1, "", str(ex)


def _parse_parcel_utf16(raw: str) -> str:
    chars = []
    for line in raw.splitlines():
        m = re.search(r"'([^']+)'", line)
        if m:
            chars.append(m.group(1))
    joined = "".join(chars)
    digits = re.findall(r"\d+", joined.replace(".", ""))
    for d in digits:
        if len(d) >= 14:
            return d[:15]
    return ""


def get_device_info() -> dict:
    rc, st_out, _ = _adb_run(["get-state"], timeout=4)
    online = rc == 0 and st_out.strip() == "device"
    if not online:
        return {"online": False, "state": st_out.strip() or "offline"}

    _, props_raw, _ = _adb_run(["shell", "getprop"], timeout=6)
    props = {}
    for line in props_raw.splitlines():
        m = re.match(r"^\[([^\]]+)\]: \[(.*)\]$", line.strip())
        if m:
            props[m.group(1)] = m.group(2)

    _, android_id, _ = _adb_run(["shell", "settings", "get", "secure", "android_id"], timeout=4)
    _, imei_raw, _ = _adb_run(
        ["shell", "service", "call", "iphonesubinfo", "1", "s16", "com.android.shell"],
        timeout=4,
    )
    imei = _parse_parcel_utf16(imei_raw)

    _, pkgs_raw, _ = _adb_run(["shell", "pm", "list", "packages"], timeout=6)
    pkgs = set(line.replace("package:", "").strip() for line in pkgs_raw.splitlines())

    _, bat_raw, _ = _adb_run(["shell", "dumpsys", "battery"], timeout=4)
    bat_level = None
    for line in bat_raw.splitlines():
        if "level:" in line:
            try:
                bat_level = int(line.split(":")[1].strip())
            except ValueError:
                pass

    _, cam_raw, _ = _adb_run(["shell", "dumpsys", "media.camera"], timeout=5)
    cam_count = 0
    m_cam = re.search(r"Number of camera devices:\s*(\d+)", cam_raw)
    if m_cam:
        cam_count = int(m_cam.group(1))

    _, tel_raw, _ = _adb_run(["shell", "dumpsys", "telephony.registry"], timeout=5)
    sig_level = None
    m_lvl = re.search(r"mWcdma=CellSignalStrengthWcdma:.*?\blevel=(\d+)", tel_raw)
    m_lte_lvl = re.search(r"mLte=CellSignalStrengthLte:.*?\blevel=(\d+)", tel_raw)
    m_nr_lvl = re.search(r"mNr=CellSignalStrengthNr:.*?\blevel\s*=\s*(\d+)", tel_raw)
    for m_cand in (m_nr_lvl, m_lte_lvl, m_lvl):
        if m_cand and int(m_cand.group(1)) > 0:
            sig_level = int(m_cand.group(1))
            break

    scr_w, scr_h = get_screen_size(refresh=True)

    return {
        "online": True,
        "state": "device",
        "model": props.get("ro.product.model", ""),
        "brand": props.get("ro.product.brand", ""),
        "manufacturer": props.get("ro.product.manufacturer", ""),
        "market_name": props.get("ro.product.marketname", ""),
        "device": props.get("ro.product.device", ""),
        "product": props.get("ro.product.name", ""),
        "hardware": props.get("ro.hardware", ""),
        "build_type": props.get("ro.build.type", ""),
        "android_version": props.get("ro.build.version.release", ""),
        "fingerprint": props.get("ro.build.fingerprint", ""),
        "serialno": props.get("ro.serialno", ""),
        "abi_list": props.get("ro.product.cpu.abilist", ""),
        "arm64_supported": "arm64-v8a" in props.get("ro.product.cpu.abilist", ""),
        "android_id": android_id.strip(),
        "imei": imei,
        "operator_alpha": props.get("gsm.operator.alpha", ""),
        "operator_numeric": props.get("gsm.operator.numeric", ""),
        "operator_iso": props.get("gsm.operator.iso-country", ""),
        "sim_operator_alpha": props.get("gsm.sim.operator.alpha", ""),
        "sim_operator_numeric": props.get("gsm.sim.operator.numeric", ""),
        "sim_state": props.get("gsm.sim.state", ""),
        "network_type": props.get("gsm.network.type", ""),
        "signal_level": sig_level,
        "battery_level": bat_level,
        "gms_installed": "com.google.android.gms" in pkgs,
        "play_store_installed": "com.android.vending" in pkgs,
        "messages_installed": "com.google.android.apps.messaging" in pkgs,
        "authenticator_installed": "com.google.android.apps.authenticator2" in pkgs,
        "camera_count": cam_count,
        "screen_width": scr_w,
        "screen_height": scr_h,
    }


def _rgb_image_to_jpeg(img_msg, quality: int = 78) -> Optional[bytes]:
    w = img_msg.format.width
    h = img_msg.format.height
    raw = img_msg.image
    if w <= 0 or h <= 0 or len(raw) < w * h * 3:
        return None
    im = Image.frombytes("RGB", (w, h), raw)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def capture_jpeg_frame(max_width: int = 450, quality: int = 78) -> Optional[bytes]:
    """Capture screen frame via Emulator gRPC framebuffer (supports FLAG_SECURE screens like Google Login!)."""
    scr_w, scr_h = get_screen_size()
    stub = _get_stub()
    if stub is not None:
        try:
            h = max(2, int(round(max_width * scr_h / scr_w / 2.0) * 2))
            fmt = emu_pb.ImageFormat(format=emu_pb.ImageFormat.RGB888, width=max_width, height=h)
            img = stub.getScreenshot(fmt, timeout=4.0)
            jpg = _rgb_image_to_jpeg(img, quality=quality)
            if jpg:
                return jpg
        except Exception:
            _reset_stub()

    # Fallback to adb screencap
    p = subprocess.run(
        [ADB_BIN, "-s", SERIAL, "exec-out", "screencap", "-p"],
        capture_output=True,
        timeout=5,
    )
    if p.returncode != 0 or not p.stdout.startswith(b"\x89PNG"):
        return None
    im = Image.open(io.BytesIO(p.stdout)).convert("RGB")
    if im.width > max_width:
        ratio = max_width / im.width
        im = im.resize((max_width, int(im.height * ratio)), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def send_mouse(x_norm: float, y_norm: float, buttons: int) -> None:
    """Real-time capacitive touch via Emulator gRPC sendMouse (<2ms latency!).
    buttons=1 -> finger down/move; buttons=0 -> finger lift."""
    scr_w, scr_h = get_screen_size()
    x = max(0, min(scr_w - 1, int(x_norm * scr_w)))
    y = max(0, min(scr_h - 1, int(y_norm * scr_h)))
    stub = _get_stub()
    if stub is not None:
        try:
            stub.sendMouse(
                emu_pb.MouseEvent(x=x, y=y, buttons=int(buttons), display=0),
                timeout=1.5,
            )
            return
        except Exception:
            _reset_stub()
    if buttons == 0:
        _adb_run(["shell", "input", "tap", str(x), str(y)], timeout=4)


def send_tap(x_norm: float, y_norm: float) -> None:
    scr_w, scr_h = get_screen_size()
    x = max(0, min(scr_w - 1, int(x_norm * scr_w)))
    y = max(0, min(scr_h - 1, int(y_norm * scr_h)))
    stub = _get_stub()
    if stub is not None:
        try:
            stub.sendMouse(emu_pb.MouseEvent(x=x, y=y, buttons=1, display=0), timeout=1.5)
            time.sleep(0.03)
            stub.sendMouse(emu_pb.MouseEvent(x=x, y=y, buttons=0, display=0), timeout=1.5)
            return
        except Exception:
            _reset_stub()
    _adb_run(["shell", "input", "tap", str(x), str(y)], timeout=4)


def send_swipe(x1: float, y1: float, x2: float, y2: float, duration_ms: int = 200) -> None:
    scr_w, scr_h = get_screen_size()
    px1 = max(0, min(scr_w - 1, int(x1 * scr_w)))
    py1 = max(0, min(scr_h - 1, int(y1 * scr_h)))
    px2 = max(0, min(scr_w - 1, int(x2 * scr_w)))
    py2 = max(0, min(scr_h - 1, int(y2 * scr_h)))
    stub = _get_stub()
    if stub is not None:
        try:
            steps = max(4, min(18, int(duration_ms / 18)))
            sleep_step = max(0.008, (duration_ms / 1000.0) / steps)
            for i in range(steps + 1):
                t = i / steps
                cx = int(px1 + (px2 - px1) * t)
                cy = int(py1 + (py2 - py1) * t)
                stub.sendMouse(emu_pb.MouseEvent(x=cx, y=cy, buttons=1, display=0), timeout=1.5)
                time.sleep(sleep_step)
            stub.sendMouse(emu_pb.MouseEvent(x=px2, y=py2, buttons=0, display=0), timeout=1.5)
            return
        except Exception:
            _reset_stub()
    dur = max(60, min(1500, int(duration_ms)))
    _adb_run(["shell", "input", "swipe", str(px1), str(py1), str(px2), str(py2), str(dur)], timeout=5)


def send_key(name_or_code: str | int) -> None:
    if isinstance(name_or_code, int):
        code = name_or_code
    else:
        key = str(name_or_code).lower().strip()
        code = KEYCODE_MAP.get(key, int(key) if key.isdigit() else 3)
    _adb_run(["shell", "input", "keyevent", str(code)], timeout=4)


def set_clipboard(text: str) -> bool:
    """Write arbitrary-length UTF-8 text (incl. Chinese & special chars) into Android clipboard via gRPC."""
    stub = _get_stub()
    if stub is None:
        return False
    try:
        stub.setClipboard(emu_pb.ClipData(text=text), timeout=5.0)
        return True
    except Exception:
        _reset_stub()
        return False


def get_clipboard() -> str:
    """Read current Android primary clipboard text via Emulator native gRPC getClipboard."""
    stub = _get_stub()
    if stub is None:
        return ""
    try:
        clip = stub.getClipboard(empty_pb2.Empty(), timeout=5.0)
        return clip.text or ""
    except Exception:
        _reset_stub()
        return ""


class ClipboardWatcher:
    """Streams real-time Android clipboard changes via gRPC streamClipboard so anything copied
    inside the Pixel is pushed immediately to the browser."""

    def __init__(self, on_change) -> None:
        self.on_change = on_change
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = False
        self._active_call = None

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self._thread is None or not self._thread.is_alive():
            self._stop = False
            self._thread = threading.Thread(target=self._worker, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop = True
        if self._active_call is not None:
            try:
                self._active_call.cancel()
            except Exception:
                pass

    def _worker(self) -> None:
        last_text = None
        while not self._stop:
            if not GRPC_AVAILABLE:
                time.sleep(2.0)
                continue
            ch = None
            try:
                ch = grpc.insecure_channel(GRPC_TARGET)
                stub = emu_rpc.EmulatorControllerStub(ch)
                call = stub.streamClipboard(empty_pb2.Empty())
                self._active_call = call
                for clip in call:
                    if self._stop:
                        call.cancel()
                        break
                    txt = clip.text or ""
                    if txt and txt != last_text:
                        last_text = txt
                        if self._loop and not self._loop.is_closed():
                            asyncio.run_coroutine_threadsafe(
                                self.on_change({"type": "clipboard_changed", "text": txt}),
                                self._loop,
                            )
            except Exception:
                time.sleep(2.0)
            finally:
                self._active_call = None
                if ch is not None:
                    try:
                        ch.close()
                    except Exception:
                        pass


def _escape_adb_input_chunk(chunk: str) -> str:
    # Escape characters for single-arg `adb shell input text <arg>`
    out = []
    for ch in chunk:
        if ch == " ":
            out.append("%s")
        elif ch in r"\&|;()<>'\"$`!*?[]{}~#":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def send_text(text: str, mode: str = "paste") -> dict:
    """Send text to focused Android input without truncation.
    - mode='paste' (default): gRPC setClipboard + KEYCODE_PASTE (279). Instant, any length, Unicode/symbols safe.
    - mode='clipboard': only writes to Android clipboard.
    - mode='type': safe 16-char chunked keystroke typing (for rare fields that block paste)."""
    if mode in ("paste", "clipboard"):
        ok = set_clipboard(text)
        if ok:
            if mode == "paste":
                time.sleep(0.06)
                _adb_run(["shell", "input", "keyevent", "279"], timeout=5)
            return {"ok": True, "mode": mode, "length": len(text)}
        # If gRPC unavailable, fall back to safe chunked typing

    # Chunked keystroke typing (16 chars per chunk, generous timeout)
    chunk_size = 16
    for i in range(0, len(text), chunk_size):
        chunk = text[i : i + chunk_size]
        escaped = _escape_adb_input_chunk(chunk)
        if escaped:
            _adb_run(["shell", "input", "text", escaped], timeout=15)
            if i + chunk_size < len(text):
                time.sleep(0.08)
    return {"ok": True, "mode": "type", "length": len(text)}


def launch_app(app_key: str) -> dict:
    if app_key not in APP_SHORTCUTS:
        raise ValueError(f"Unknown app shortcut: {app_key}")
    pkg, activity = APP_SHORTCUTS[app_key]
    if activity:
        rc, out, err = _adb_run(["shell", "am", "start", "-n", f"{pkg}/{activity}"], timeout=6)
    else:
        rc, out, err = _adb_run(
            ["shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"],
            timeout=6,
        )
    return {"ok": rc == 0, "package": pkg, "out": out.strip(), "err": err.strip()}


class ScreenBroadcaster:
    """Streams real-time JPEG frames directly from Emulator gRPC `streamScreenshot`
    (with automatic reconnect and FLAG_SECURE support for Google Sign-In & Authenticator)."""

    def __init__(self) -> None:
        self.clients: set[asyncio.Queue] = set()
        self.latest_frame: Optional[bytes] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = False
        self._active_call = None

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self._thread is None or not self._thread.is_alive():
            self._stop = False
            self._thread = threading.Thread(target=self._worker, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop = True
        if self._active_call is not None:
            try:
                self._active_call.cancel()
            except Exception:
                pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        self.clients.add(q)
        if self.latest_frame:
            try:
                q.put_nowait(self.latest_frame)
            except asyncio.QueueFull:
                pass
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.clients.discard(q)

    def _publish_from_thread(self, frame: bytes) -> None:
        self.latest_frame = frame
        if not self._loop or self._loop.is_closed():
            return
        self._loop.call_soon_threadsafe(self._dispatch_frame, frame)

    def _dispatch_frame(self, frame: bytes) -> None:
        for q in list(self.clients):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                pass

    def _worker(self) -> None:
        min_interval = 1.0 / 24.0  # Cap at ~24fps to keep bandwidth crisp and smooth
        while not self._stop:
            if not self.clients:
                time.sleep(0.25)
                continue

            if not GRPC_AVAILABLE:
                frame = capture_jpeg_frame(450, 76)
                if frame:
                    self._publish_from_thread(frame)
                time.sleep(0.2)
                continue

            ch = None
            try:
                ch = grpc.insecure_channel(
                    GRPC_TARGET,
                    options=[("grpc.max_receive_message_length", 32 * 1024 * 1024)],
                )
                stub = emu_rpc.EmulatorControllerStub(ch)
                scr_w, scr_h = get_screen_size(refresh=True)
                stream_w = 450
                stream_h = max(2, int(round(stream_w * scr_h / scr_w / 2.0) * 2))
                fmt = emu_pb.ImageFormat(
                    format=emu_pb.ImageFormat.RGB888, width=stream_w, height=stream_h
                )
                # First emit an immediate snapshot so client never waits on a static screen
                first = stub.getScreenshot(fmt, timeout=4.0)
                jpg = _rgb_image_to_jpeg(first, quality=78)
                if jpg:
                    self._publish_from_thread(jpg)

                # Now open continuous server-push framebuffer stream!
                call = stub.streamScreenshot(fmt)
                self._active_call = call
                last_emit = 0.0
                last_dim_check = time.monotonic()
                for img in call:
                    if self._stop or not self.clients:
                        call.cancel()
                        break
                    now = time.monotonic()
                    if now - last_dim_check >= 6.0:
                        last_dim_check = now
                        cw, ch = get_screen_size()
                        new_h = max(2, int(round(stream_w * ch / cw / 2.0) * 2))
                        if new_h != stream_h:
                            call.cancel()
                            break
                    if now - last_emit < min_interval:
                        continue
                    jpg = _rgb_image_to_jpeg(img, quality=78)
                    if jpg:
                        self._publish_from_thread(jpg)
                        last_emit = now
            except Exception:
                time.sleep(1.0)
            finally:
                self._active_call = None
                if ch is not None:
                    try:
                        ch.close()
                    except Exception:
                        pass
