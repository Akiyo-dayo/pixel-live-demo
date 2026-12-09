#!/usr/bin/env python3
"""Local Draggable Transparent Screen-Region Camera Bridge for Android Live Demo Studio.

Drag this always-on-top transparent viewfinder window over any QR code or window region
on your local desktop; its contents are streamed in real time over WSS (/ws/camera)
directly into the remote virtual Android camera (/dev/video0) for instant scanning.

Dependencies (lightweight):
    pip install pillow websocket-client mss
(On Windows, Pillow's ImageGrab works automatically as fallback even if mss is omitted.)
"""
from __future__ import annotations

import argparse
import io
import json
import os
import platform
import ssl
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode, urlparse

# --- Fix Windows High-DPI coordinate scaling BEFORE creating Tk root ---
if platform.system() == "Windows":
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Per-Monitor DPI Aware
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import tkinter as tk
from PIL import Image

try:
    import mss  # type: ignore

    HAS_MSS = True
except Exception:
    mss = None
    HAS_MSS = False

try:
    from PIL import ImageGrab

    HAS_IMAGEGRAB = True
except Exception:
    ImageGrab = None
    HAS_IMAGEGRAB = False

try:
    import websocket  # websocket-client

    HAS_WS = True
except Exception:
    websocket = None
    HAS_WS = False

CONFIG_PATH = Path.home() / ".pixel_cam_bridge.json"
TRANSPARENT_KEY = "#ff00fe"
BORDER_PX = 3
HEADER_H = 34
RESIZE_GRIP = 16


def build_ws_camera_url(server_url: str, token: str, source: str = "desktop_overlay") -> str:
    raw = (server_url or "").strip()
    if not raw:
        raise ValueError("服务器地址不能为空")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        ws_scheme = "wss"
    elif scheme == "http":
        ws_scheme = "ws"
    elif scheme in ("ws", "wss"):
        ws_scheme = scheme
    else:
        ws_scheme = "wss"

    netloc = parsed.netloc or parsed.path
    path = parsed.path if parsed.netloc else ""
    if not path or path == "/":
        path = "/ws/camera"
    elif not path.endswith("/ws/camera"):
        path = path.rstrip("/") + "/ws/camera"

    qs = urlencode({"token": token.strip(), "source": source})
    return f"{ws_scheme}://{netloc}{path}?{qs}"


def load_saved_config() -> dict:
    defaults = {
        "server_url": "https://127.0.0.1:8443",
        "token": "",
        "fps": 12,
        "quality": 84,
        "fit_mode": "qr_center",
        "enhance_qr": False,
        "invert": False,
        "insecure": True,
        "width": 320,
        "height": 320,
        "x": 160,
        "y": 140,
    }
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            defaults.update(data)
        except Exception:
            pass
    return defaults


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


class ScreenStreamer:
    """Background capture & WebSocket frame sender."""

    def __init__(self, get_bbox_fn, on_status_fn) -> None:
        self.get_bbox_fn = get_bbox_fn
        self.on_status_fn = on_status_fn
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ws = None

        self.server_url = ""
        self.token = ""
        self.fps = 12
        self.quality = 84
        self.fit_mode = "qr_center"
        self.enhance_qr = False
        self.invert = False
        self.insecure = True
        self.paused = False
        self.connected = False
        self.actual_fps = 0.0
        self.last_error = ""
        self._config_dirty = False

    def configure(
        self,
        server_url: str,
        token: str,
        fps: int = 12,
        quality: int = 84,
        fit_mode: str = "qr_center",
        enhance_qr: bool = False,
        invert: bool = False,
        insecure: bool = True,
    ) -> None:
        with self._lock:
            self.server_url = server_url.strip()
            self.token = token.strip()
            self.fps = max(1, min(20, int(fps)))
            self.quality = max(45, min(95, int(quality)))
            self.fit_mode = fit_mode
            self.enhance_qr = bool(enhance_qr)
            self.invert = bool(invert)
            self.insecure = bool(insecure)
            self._config_dirty = True

    def set_runtime_flags(
        self,
        fit_mode: Optional[str] = None,
        enhance_qr: Optional[bool] = None,
        invert: Optional[bool] = None,
        paused: Optional[bool] = None,
    ) -> None:
        with self._lock:
            if fit_mode is not None:
                self.fit_mode = fit_mode
                self._config_dirty = True
            if enhance_qr is not None:
                self.enhance_qr = bool(enhance_qr)
                self._config_dirty = True
            if invert is not None:
                self.invert = bool(invert)
                self._config_dirty = True
            if paused is not None:
                self.paused = bool(paused)

    def start(self) -> None:
        if not HAS_WS:
            self.last_error = "缺少 websocket-client，请运行: pip install websocket-client pillow mss"
            self.on_status_fn("error", self.last_error, 0.0)
            return
        self.stop()
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self.connected = False
        self.actual_fps = 0.0

    def _grab_region(self, sct, bbox: tuple[int, int, int, int]) -> Optional[Image.Image]:
        left, top, right, bottom = bbox
        w = right - left
        h = bottom - top
        if w < 16 or h < 16:
            return None
        if sct is not None:
            raw = sct.grab({"left": left, "top": top, "width": w, "height": h})
            return Image.frombytes("RGB", raw.size, raw.rgb)
        if HAS_IMAGEGRAB:
            return ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True).convert("RGB")
        return None

    def _run(self) -> None:
        sct = mss.mss() if HAS_MSS else None
        try:
            while not self._stop_evt.is_set():
                with self._lock:
                    url_raw = self.server_url
                    tok = self.token
                    insecure = self.insecure
                try:
                    ws_url = build_ws_camera_url(url_raw, tok, source="desktop_overlay")
                except ValueError as e:
                    self.last_error = str(e)
                    self.on_status_fn("error", self.last_error, 0.0)
                    time.sleep(1.0)
                    return

                self.on_status_fn("connecting", "正在连接虚拟摄像头通道...", 0.0)
                sslopt = {"cert_reqs": ssl.CERT_NONE} if (ws_url.startswith("wss://") and insecure) else {}
                ws = None
                try:
                    ws = websocket.create_connection(ws_url, timeout=6.0, sslopt=sslopt)
                    ws.settimeout(4.0)
                    self._ws = ws
                    self.connected = True
                    self.last_error = ""
                    self._send_hello(ws)
                    self.on_status_fn("connected", "已连接 · 实时推送中", 0.0)
                    self._stream_loop(ws, sct)
                except Exception as ex:
                    self.connected = False
                    self.actual_fps = 0.0
                    self.last_error = str(ex)
                    self.on_status_fn("reconnecting", f"重连中: {str(ex)[:48]}", 0.0)
                finally:
                    self._ws = None
                    if ws is not None:
                        try:
                            ws.close()
                        except Exception:
                            pass
                if not self._stop_evt.is_set():
                    self._stop_evt.wait(1.5)
        finally:
            if sct is not None:
                try:
                    sct.close()
                except Exception:
                    pass

    def _send_hello(self, ws) -> None:
        with self._lock:
            msg = {
                "type": "hello",
                "source": "desktop_overlay",
                "fit_mode": self.fit_mode,
                "enhance_qr": self.enhance_qr,
                "invert": self.invert,
            }
            self._config_dirty = False
        ws.send(json.dumps(msg))

    def _stream_loop(self, ws, sct) -> None:
        last_sig = None
        last_send_ts = 0.0
        sent_count = 0
        fps_window_start = time.monotonic()

        while not self._stop_evt.is_set():
            t0 = time.monotonic()
            with self._lock:
                fps = self.fps
                quality = self.quality
                paused = self.paused
                dirty = self._config_dirty
                fit_mode = self.fit_mode
                enhance_qr = self.enhance_qr
                invert = self.invert
                if dirty:
                    self._config_dirty = False

            if dirty:
                ws.send(
                    json.dumps(
                        {
                            "type": "config",
                            "fit_mode": fit_mode,
                            "enhance_qr": enhance_qr,
                            "invert": invert,
                        }
                    )
                )

            if paused:
                self.on_status_fn("paused", "已暂停推流（拖动就位后点恢复）", 0.0)
                time.sleep(0.2)
                continue

            bbox = self.get_bbox_fn()
            im = self._grab_region(sct, bbox) if bbox else None
            if im is not None:
                # Cap longest edge to 640px for crisp QR readability with minimal bandwidth
                if max(im.width, im.height) > 640:
                    im.thumbnail((640, 640), Image.Resampling.BILINEAR)
                sig = im.resize((16, 16), Image.Resampling.BILINEAR).convert("L").tobytes()
                now = time.monotonic()
                # Full FPS when region moves/changes, 1.5 FPS keepalive when completely static
                if sig != last_sig or (now - last_send_ts) >= 0.65:
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=quality, optimize=False)
                    ws.send_binary(buf.getvalue())
                    last_sig = sig
                    last_send_ts = now
                    sent_count += 1

            now2 = time.monotonic()
            if now2 - fps_window_start >= 1.0:
                self.actual_fps = round(sent_count / (now2 - fps_window_start), 1)
                sent_count = 0
                fps_window_start = now2
                self.on_status_fn("connected", f"推送中 {self.actual_fps:.1f} fps", self.actual_fps)

            elapsed = time.monotonic() - t0
            sleep_s = (1.0 / max(1, fps)) - elapsed
            if sleep_s > 0:
                time.sleep(sleep_s)


class FloatingViewfinderApp:
    """Always-on-top draggable & resizable transparent viewfinder window."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.cfg = load_saved_config()
        if args.url:
            self.cfg["server_url"] = args.url
        if args.token is not None:
            self.cfg["token"] = args.token
        if args.fps:
            self.cfg["fps"] = args.fps
        if args.size and "x" in args.size.lower():
            try:
                sw, sh = args.size.lower().split("x", 1)
                self.cfg["width"] = max(140, int(sw))
                self.cfg["height"] = max(140, int(sh))
            except ValueError:
                pass
        if args.no_insecure:
            self.cfg["insecure"] = False

        self.root = tk.Tk()
        self.root.title("扫码取景小窗 · Android 虚拟摄像头")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)

        self.is_windows = platform.system() == "Windows"
        if self.is_windows:
            self.root.config(bg=TRANSPARENT_KEY)
            self.root.attributes("-transparentcolor", TRANSPARENT_KEY)
        else:
            # macOS / Linux fallback: translucent frame window
            self.root.config(bg="#111827")
            try:
                self.root.attributes("-alpha", 0.35)
            except Exception:
                pass

        win_w = int(self.cfg["width"]) + BORDER_PX * 2
        win_h = int(self.cfg["height"]) + HEADER_H + BORDER_PX * 2
        x = int(self.cfg.get("x", 160))
        y = int(self.cfg.get("y", 140))
        self.root.geometry(f"{win_w}x{win_h}+{x}+{y}")

        self._drag_origin = (0, 0)
        self._win_origin = (0, 0)
        self._resize_mode = False
        self._resize_origin = (0, 0, win_w, win_h)
        self._settings_open = False
        self._bbox_lock = threading.Lock()
        self._cached_bbox = (x + BORDER_PX, y + HEADER_H + BORDER_PX, x + win_w - BORDER_PX, y + win_h - BORDER_PX)

        self._build_ui()
        self.streamer = ScreenStreamer(self._get_capture_bbox, self._on_stream_status)
        self.root.bind("<Configure>", self._on_configure)
        self.root.bind("<Escape>", lambda _e: self._quit())
        self._update_cached_bbox()

        if self.cfg.get("token"):
            self._start_stream()
        else:
            self._toggle_settings(force=True)
            self._set_status_ui("idle", "请点击 ⚙ 填入服务器地址与口令")

    def _build_ui(self) -> None:
        # Outer green neon border container
        self.frame_outer = tk.Frame(self.root, bg="#22c55e")
        self.frame_outer.pack(fill="both", expand=True)

        # Header control bar (draggable)
        self.header = tk.Frame(self.frame_outer, bg="#0f172a", height=HEADER_H)
        self.header.pack(fill="x", side="top", padx=BORDER_PX, pady=(BORDER_PX, 0))
        self.header.pack_propagate(False)

        self.dot = tk.Label(self.header, text="●", fg="#f59e0b", bg="#0f172a", font=("Segoe UI", 10, "bold"))
        self.dot.pack(side="left", padx=(6, 3))

        self.status_lbl = tk.Label(
            self.header,
            text="拖动此栏框住二维码",
            fg="#e2e8f0",
            bg="#0f172a",
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        )
        self.status_lbl.pack(side="left", fill="x", expand=True)

        btn_cfg = dict(
            bg="#1e293b",
            fg="#e2e8f0",
            activebackground="#334155",
            activeforeground="#ffffff",
            bd=0,
            padx=6,
            pady=2,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )

        self.btn_enh = tk.Button(self.header, text="增强", command=self._toggle_enhance, **btn_cfg)
        self.btn_enh.pack(side="right", padx=2, pady=4)

        self.btn_pause = tk.Button(self.header, text="⏸", command=self._toggle_pause, **btn_cfg)
        self.btn_pause.pack(side="right", padx=2, pady=4)

        self.btn_cfg = tk.Button(self.header, text="⚙", command=self._toggle_settings, **btn_cfg)
        self.btn_cfg.pack(side="right", padx=2, pady=4)

        self.btn_close = tk.Button(
            self.header,
            text="✕",
            command=self._quit,
            bg="#7f1d1d",
            fg="#fecaca",
            activebackground="#dc2626",
            activeforeground="#ffffff",
            bd=0,
            padx=6,
            pady=2,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        self.btn_close.pack(side="right", padx=(2, 4), pady=4)

        # Collapsible settings drawer (hidden during normal scanning so view stays unobstructed)
        self.settings_panel = tk.Frame(self.frame_outer, bg="#131c2e")

        def _row(label_text: str):
            f = tk.Frame(self.settings_panel, bg="#131c2e")
            f.pack(fill="x", padx=8, pady=3)
            tk.Label(f, text=label_text, fg="#94a3b8", bg="#131c2e", font=("Microsoft YaHei UI", 8), width=9, anchor="w").pack(side="left")
            return f

        r1 = _row("服务器")
        self.ent_url = tk.Entry(r1, bg="#0b1220", fg="#f8fafc", insertbackground="#fff", bd=1, relief="flat")
        self.ent_url.insert(0, self.cfg.get("server_url", ""))
        self.ent_url.pack(side="left", fill="x", expand=True)

        r2 = _row("访问口令")
        self.ent_tok = tk.Entry(r2, bg="#0b1220", fg="#f8fafc", insertbackground="#fff", bd=1, relief="flat", show="*")
        self.ent_tok.insert(0, self.cfg.get("token", ""))
        self.ent_tok.pack(side="left", fill="x", expand=True)

        r3 = _row("选项")
        self.var_fps = tk.IntVar(value=int(self.cfg.get("fps", 12)))
        self.var_enh = tk.BooleanVar(value=bool(self.cfg.get("enhance_qr", False)))
        self.var_inv = tk.BooleanVar(value=bool(self.cfg.get("invert", False)))
        self.var_fit = tk.StringVar(value=self.cfg.get("fit_mode", "qr_center"))

        tk.Label(r3, text="FPS", fg="#94a3b8", bg="#131c2e", font=("Segoe UI", 8)).pack(side="left")
        tk.Spinbox(r3, from_=2, to=20, width=3, textvariable=self.var_fps, bg="#0b1220", fg="#fff", bd=0).pack(side="left", padx=(2, 6))
        tk.Checkbutton(
            r3, text="对比增强", variable=self.var_enh, command=self._sync_flags,
            bg="#131c2e", fg="#cbd5e1", selectcolor="#0b1220", activebackground="#131c2e", font=("Microsoft YaHei UI", 8)
        ).pack(side="left")
        tk.Checkbutton(
            r3, text="反色", variable=self.var_inv, command=self._sync_flags,
            bg="#131c2e", fg="#cbd5e1", selectcolor="#0b1220", activebackground="#131c2e", font=("Microsoft YaHei UI", 8)
        ).pack(side="left")

        r4 = _row("快捷尺寸")
        for sz in (240, 320, 440):
            tk.Button(
                r4, text=f"{sz}²", command=lambda s=sz: self._set_hole_size(s, s),
                bg="#1e293b", fg="#cbd5e1", bd=0, padx=6, pady=1, font=("Segoe UI", 8), cursor="hand2"
            ).pack(side="left", padx=2)
        tk.Button(
            r4, text="连接并开始", command=self._apply_and_connect,
            bg="#2563eb", fg="#fff", bd=0, padx=10, pady=2, font=("Microsoft YaHei UI", 8, "bold"), cursor="hand2"
        ).pack(side="right")

        # Transparent viewfinder aperture (the hollow window!)
        hole_bg = TRANSPARENT_KEY if self.is_windows else "#000000"
        self.aperture = tk.Frame(self.frame_outer, bg=hole_bg)
        self.aperture.pack(fill="both", expand=True, padx=BORDER_PX, pady=(0, BORDER_PX))

        # Bottom-right resize grip overlaid on the green corner
        self.grip = tk.Label(
            self.frame_outer,
            text="◢",
            fg="#052e16",
            bg="#22c55e",
            font=("Segoe UI", 9, "bold"),
            cursor="size_nw_se",
        )
        self.grip.place(relx=1.0, rely=1.0, anchor="se", width=RESIZE_GRIP, height=RESIZE_GRIP)

        # Bind drag on header, status label, dot and green border
        for widget in (self.header, self.status_lbl, self.dot, self.frame_outer):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._do_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)

        self.grip.bind("<ButtonPress-1>", self._start_resize)
        self.grip.bind("<B1-Motion>", self._do_resize)
        self.grip.bind("<ButtonRelease-1>", self._end_resize)
        self._refresh_enh_btn()

    def _start_drag(self, event) -> None:
        self._resize_mode = False
        self._drag_origin = (event.x_root, event.y_root)
        self._win_origin = (self.root.winfo_x(), self.root.winfo_y())

    def _do_drag(self, event) -> None:
        if self._resize_mode:
            return
        dx = event.x_root - self._drag_origin[0]
        dy = event.y_root - self._drag_origin[1]
        nx = self._win_origin[0] + dx
        ny = self._win_origin[1] + dy
        self.root.geometry(f"+{nx}+{ny}")
        self._update_cached_bbox()

    def _end_drag(self, _event) -> None:
        self._persist_geometry()

    def _start_resize(self, event) -> None:
        self._resize_mode = True
        self._resize_origin = (
            event.x_root,
            event.y_root,
            self.root.winfo_width(),
            self.root.winfo_height(),
        )

    def _do_resize(self, event) -> None:
        if not self._resize_mode:
            return
        ox, oy, ow, oh = self._resize_origin
        nw = max(180, ow + (event.x_root - ox))
        nh = max(180 + HEADER_H, oh + (event.y_root - oy))
        self.root.geometry(f"{nw}x{nh}")
        self._update_cached_bbox()

    def _end_resize(self, _event) -> None:
        self._resize_mode = False
        self._persist_geometry()

    def _set_hole_size(self, w: int, h: int) -> None:
        extra_h = self.settings_panel.winfo_reqheight() if self._settings_open else 0
        self.root.geometry(f"{w + BORDER_PX * 2}x{h + HEADER_H + extra_h + BORDER_PX * 2}")
        self.root.update_idletasks()
        self._update_cached_bbox()
        self._persist_geometry()

    def _on_configure(self, _event=None) -> None:
        self._update_cached_bbox()

    def _update_cached_bbox(self) -> None:
        try:
            ax = self.aperture.winfo_rootx()
            ay = self.aperture.winfo_rooty()
            aw = self.aperture.winfo_width()
            ah = self.aperture.winfo_height()
            if aw >= 20 and ah >= 20:
                with self._bbox_lock:
                    self._cached_bbox = (ax, ay, ax + aw, ay + ah)
        except Exception:
            pass

    def _get_capture_bbox(self) -> tuple[int, int, int, int]:
        with self._bbox_lock:
            return self._cached_bbox

    def _persist_geometry(self) -> None:
        self.cfg["x"] = self.root.winfo_x()
        self.cfg["y"] = self.root.winfo_y()
        self.cfg["width"] = max(140, self.aperture.winfo_width())
        self.cfg["height"] = max(140, self.aperture.winfo_height())
        save_config(self.cfg)

    def _toggle_settings(self, force: Optional[bool] = None) -> None:
        show = (not self._settings_open) if force is None else force
        if show == self._settings_open:
            return
        self._settings_open = show
        cur_w = self.root.winfo_width()
        cur_h = self.root.winfo_height()
        if show:
            self.settings_panel.pack(fill="x", side="top", before=self.aperture, padx=BORDER_PX)
            self.root.update_idletasks()
            ph = self.settings_panel.winfo_reqheight()
            self.root.geometry(f"{max(cur_w, 330)}x{cur_h + ph}")
        else:
            ph = self.settings_panel.winfo_height()
            self.settings_panel.pack_forget()
            self.root.geometry(f"{cur_w}x{max(180 + HEADER_H, cur_h - ph)}")
        self.root.update_idletasks()
        self._update_cached_bbox()

    def _toggle_enhance(self) -> None:
        self.var_enh.set(not self.var_enh.get())
        self._sync_flags()

    def _refresh_enh_btn(self) -> None:
        if self.var_enh.get():
            self.btn_enh.config(bg="#2563eb", fg="#ffffff")
        else:
            self.btn_enh.config(bg="#1e293b", fg="#e2e8f0")

    def _sync_flags(self) -> None:
        self._refresh_enh_btn()
        self.cfg["enhance_qr"] = bool(self.var_enh.get())
        self.cfg["invert"] = bool(self.var_inv.get())
        self.cfg["fit_mode"] = self.var_fit.get()
        save_config(self.cfg)
        self.streamer.set_runtime_flags(
            fit_mode=self.cfg["fit_mode"],
            enhance_qr=self.cfg["enhance_qr"],
            invert=self.cfg["invert"],
        )

    def _toggle_pause(self) -> None:
        paused = not self.streamer.paused
        self.streamer.set_runtime_flags(paused=paused)
        self.btn_pause.config(text="▶" if paused else "⏸")
        if paused:
            self.frame_outer.config(bg="#f59e0b")
            self.grip.config(bg="#f59e0b")
        else:
            self.frame_outer.config(bg="#22c55e")
            self.grip.config(bg="#22c55e")

    def _apply_and_connect(self) -> None:
        self.cfg["server_url"] = self.ent_url.get().strip()
        self.cfg["token"] = self.ent_tok.get().strip()
        self.cfg["fps"] = int(self.var_fps.get())
        self.cfg["enhance_qr"] = bool(self.var_enh.get())
        self.cfg["invert"] = bool(self.var_inv.get())
        save_config(self.cfg)
        self._toggle_settings(force=False)
        self._start_stream()

    def _start_stream(self) -> None:
        self.streamer.configure(
            server_url=self.cfg["server_url"],
            token=self.cfg["token"],
            fps=int(self.cfg.get("fps", 12)),
            quality=int(self.cfg.get("quality", 84)),
            fit_mode=self.cfg.get("fit_mode", "qr_center"),
            enhance_qr=bool(self.cfg.get("enhance_qr", False)),
            invert=bool(self.cfg.get("invert", False)),
            insecure=bool(self.cfg.get("insecure", True)),
        )
        self.streamer.start()

    def _on_stream_status(self, state: str, text: str, _fps: float) -> None:
        try:
            self.root.after(0, self._set_status_ui, state, text)
        except Exception:
            pass

    def _set_status_ui(self, state: str, text: str) -> None:
        colors = {
            "connected": "#22c55e",
            "connecting": "#38bdf8",
            "reconnecting": "#f59e0b",
            "paused": "#f59e0b",
            "error": "#ef4444",
            "idle": "#94a3b8",
        }
        c = colors.get(state, "#94a3b8")
        self.dot.config(fg=c)
        with self._bbox_lock:
            l, t, r, b = self._cached_bbox
        dims = f"{r - l}×{b - t}"
        self.status_lbl.config(text=f"{text} [{dims}]")

    def _quit(self) -> None:
        self._persist_geometry()
        self.streamer.stop()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Local draggable transparent screen-capture camera bridge for Android Live Demo Studio"
    )
    p.add_argument("--url", default="", help="Demo console URL, e.g. https://1.2.3.4:8443")
    p.add_argument("--token", default=None, help="Console PIXEL_ACCESS_TOKEN")
    p.add_argument("--fps", type=int, default=0, help="Target capture FPS (default: 12)")
    p.add_argument("--size", default="", help="Initial aperture WxH, e.g. 320x320")
    p.add_argument("--no-insecure", action="store_true", help="Enforce strict TLS certificate verification")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    app = FloatingViewfinderApp(args)
    app.run()


if __name__ == "__main__":
    main()
