"""FastAPI + WebSocket control plane for the Multi-Device Android Live Demo Platform."""
from __future__ import annotations

import asyncio
import io
import os
import secrets
import socket
import struct
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import qrcode
from fastapi import (
    Cookie,
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from PIL import Image
from pydantic import BaseModel

from adb_bridge import (
    ClipboardWatcher,
    ScreenBroadcaster,
    capture_jpeg_frame,
    get_clipboard,
    get_device_info,
    invalidate_screen_size_cache,
    launch_app,
    send_key,
    send_mouse,
    send_swipe,
    send_tap,
    send_text,
)
from camera_feeder import pack_frame_flags
from carrier_db import list_carriers, resolve_us_number
from device_manager import apply_device_profile, detect_spoof_capability
from device_profiles import build_effective_profile, list_device_profiles
from modem_manager import apply_carrier_profile, apply_runtime_signal, set_no_sim_mode
from sms_bridge import (
    OutboundSmsWatcher,
    inject_inbound_sms,
    load_state,
    query_android_sms,
    save_state,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_DIR = Path(os.environ.get("PIXEL_DEMO_DIR", "/opt/pixel-demo"))
STATIC_DIR = BASE_DIR / "static" if (BASE_DIR / "static").exists() else REPO_ROOT / "static"
TOOLS_DIR = BASE_DIR / "tools" if (BASE_DIR / "tools").exists() else REPO_ROOT / "tools"
CAMERA_IMG = BASE_DIR / "camera" / "current.png"
CAMERA_FEED_HOST = os.environ.get("CAMERA_FEED_HOST", "127.0.0.1")
CAMERA_FEED_PORT = int(os.environ.get("CAMERA_FEED_PORT", "18555"))
ACCESS_TOKEN = os.environ.get("PIXEL_ACCESS_TOKEN", "pixel-demo-token")


class LiveCameraHub:
    """Low-latency in-memory camera frame router: forwards live WebSocket/HTTP frames
    directly to camera_feeder.py over loopback TCP (zero disk churn) and serves live preview."""

    def __init__(self, host: str = CAMERA_FEED_HOST, port: int = CAMERA_FEED_PORT) -> None:
        self.host = host
        self.port = port
        self._sock: Optional[socket.socket] = None
        self._sock_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self.latest_jpeg: Optional[bytes] = None
        self.latest_ts: float = 0.0
        self.source: str = "static"
        self.fit_mode: str = "qr_center"
        self.enhance_qr: bool = False
        self.invert: bool = False
        self.active_streams: int = 0
        self.total_frames: int = 0
        self._frame_times: deque[float] = deque(maxlen=60)
        self.feeder_connected: bool = False

    def _send_to_feeder_locked(self, data: bytes, flags: int) -> bool:
        header = struct.pack("!IB", len(data), flags)
        for attempt in range(2):
            try:
                if self._sock is None:
                    s = socket.create_connection((self.host, self.port), timeout=0.6)
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    s.settimeout(1.0)
                    self._sock = s
                self._sock.sendall(header + data)
                self.feeder_connected = True
                return True
            except OSError:
                if self._sock is not None:
                    try:
                        self._sock.close()
                    except Exception:
                        pass
                    self._sock = None
                self.feeder_connected = False
                if attempt == 1:
                    return False
        return False

    def push_frame(
        self,
        raw_bytes: bytes,
        source: Optional[str] = None,
        fit_mode: Optional[str] = None,
        enhance_qr: Optional[bool] = None,
        invert: Optional[bool] = None,
    ) -> dict:
        now = time.time()
        with self._state_lock:
            if source:
                self.source = source
            if fit_mode in ("qr_center", "fill_portrait", "full_frame"):
                self.fit_mode = fit_mode
            if enhance_qr is not None:
                self.enhance_qr = bool(enhance_qr)
            if invert is not None:
                self.invert = bool(invert)
            eff_fit = self.fit_mode
            eff_enh = self.enhance_qr
            eff_inv = self.invert
            self.latest_jpeg = raw_bytes
            self.latest_ts = now
            self.total_frames += 1
            self._frame_times.append(now)

        flags = pack_frame_flags(eff_fit, eff_enh, eff_inv)
        with self._sock_lock:
            pushed = self._send_to_feeder_locked(raw_bytes, flags)
        return {"pushed_to_feeder": pushed, "ts": int(now * 1000)}

    def update_config(
        self,
        fit_mode: Optional[str] = None,
        enhance_qr: Optional[bool] = None,
        invert: Optional[bool] = None,
    ) -> dict:
        with self._state_lock:
            if fit_mode in ("qr_center", "fill_portrait", "full_frame"):
                self.fit_mode = fit_mode
            if enhance_qr is not None:
                self.enhance_qr = bool(enhance_qr)
            if invert is not None:
                self.invert = bool(invert)
            latest = self.latest_jpeg
            eff_fit, eff_enh, eff_inv = self.fit_mode, self.enhance_qr, self.invert
        if latest:
            flags = pack_frame_flags(eff_fit, eff_enh, eff_inv)
            with self._sock_lock:
                self._send_to_feeder_locked(latest, flags)
        return self.get_status()

    def get_status(self) -> dict:
        now = time.time()
        with self._state_lock:
            recent = [t for t in self._frame_times if now - t <= 2.5]
            fps = 0.0
            if len(recent) >= 2:
                span = max(0.2, recent[-1] - recent[0])
                fps = round((len(recent) - 1) / span, 1)
            elif len(recent) == 1 and (now - recent[0]) < 1.0:
                fps = 1.0
            live_active = self.active_streams > 0 and (now - self.latest_ts) < 5.0
            return {
                "live_active": live_active,
                "active_streams": self.active_streams,
                "source": self.source,
                "fps": fps if self.active_streams > 0 else 0.0,
                "total_frames": self.total_frames,
                "last_frame_ts": int(self.latest_ts * 1000) if self.latest_ts else 0,
                "fit_mode": self.fit_mode,
                "enhance_qr": self.enhance_qr,
                "invert": self.invert,
                "feeder_connected": self.feeder_connected,
            }


broadcaster = ScreenBroadcaster()
camera_hub = LiveCameraHub()
event_clients: set[asyncio.Queue] = set()
carrier_lock = asyncio.Lock()


async def broadcast_event(evt: dict) -> None:
    for q in list(event_clients):
        try:
            q.put_nowait(evt)
        except asyncio.QueueFull:
            pass


sms_watcher = OutboundSmsWatcher(on_event=broadcast_event)
clipboard_watcher = ClipboardWatcher(on_change=broadcast_event)


@asynccontextmanager
async def lifespan(app: FastAPI):
    broadcaster.start()
    sms_watcher.start()
    clipboard_watcher.start()
    try:
        yield
    finally:
        clipboard_watcher.stop()
        sms_watcher.stop()
        broadcaster.stop()


app = FastAPI(title="Android Live Demo Studio", lifespan=lifespan)


def _is_authed(
    token_q: Optional[str] = None,
    x_access_token: Optional[str] = None,
    pixel_auth: Optional[str] = None,
) -> bool:
    for cand in (token_q, x_access_token, pixel_auth):
        if cand and secrets.compare_digest(cand, ACCESS_TOKEN):
            return True
    return False


def require_auth(
    token: Optional[str] = Query(default=None),
    x_access_token: Optional[str] = Header(default=None),
    pixel_auth: Optional[str] = Cookie(default=None),
) -> None:
    if not _is_authed(token, x_access_token, pixel_auth):
        raise HTTPException(status_code=401, detail="Unauthorized: invalid access token")


def _active_device_profile(state: Optional[dict] = None):
    st = state if state is not None else load_state()
    return build_effective_profile(
        st.get("device_profile", "pixel_7_pro"),
        overrides=st.get("device_overrides") or None,
    )


# ---------- Auth & UI ----------


@app.get("/", response_class=HTMLResponse)
async def root_page(
    request: Request,
    token: Optional[str] = Query(default=None),
    pixel_auth: Optional[str] = Cookie(default=None),
):
    if token and secrets.compare_digest(token, ACCESS_TOKEN):
        resp = RedirectResponse(url="/", status_code=302)
        resp.set_cookie(
            key="pixel_auth",
            value=ACCESS_TOKEN,
            httponly=True,
            samesite="lax",
            secure=(request.url.scheme == "https"),
            max_age=86400 * 14,
        )
        return resp
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(content=html)


class LoginReq(BaseModel):
    token: str


@app.post("/api/auth/login")
async def auth_login(req: LoginReq, request: Request, response: Response):
    if not secrets.compare_digest(req.token.strip(), ACCESS_TOKEN):
        raise HTTPException(status_code=401, detail="访问口令错误")
    response.set_cookie(
        key="pixel_auth",
        value=ACCESS_TOKEN,
        httponly=True,
        samesite="lax",
        secure=(request.url.scheme == "https"),
        max_age=86400 * 14,
    )
    return {"ok": True}


@app.get("/api/auth/check")
async def auth_check(
    token: Optional[str] = Query(default=None),
    x_access_token: Optional[str] = Header(default=None),
    pixel_auth: Optional[str] = Cookie(default=None),
):
    return {"authenticated": _is_authed(token, x_access_token, pixel_auth)}


@app.get("/api/health")
async def health():
    return {"ok": True, "ts": int(time.time())}


# ---------- Device Status, Profile Switching & Control ----------


@app.get("/api/status", dependencies=[Depends(require_auth)])
async def get_status():
    state = load_state()
    dev_profile = _active_device_profile(state)
    dev = await asyncio.to_thread(get_device_info)
    spoof_cap = await asyncio.to_thread(detect_spoof_capability, dev_profile)
    resolved = resolve_us_number(
        state["phone11"],
        carrier_override=state.get("carrier_code"),
        tac_prefixes=dev_profile.tac_prefixes,
    )
    return {
        "device": dev,
        "device_profile": dev_profile.to_dict(),
        "device_profiles": list_device_profiles(),
        "spoof_capability": spoof_cap,
        "camera": camera_hub.get_status(),
        "profile": {
            "phone11": state["phone11"],
            "e164": resolved["e164"],
            "pretty": resolved["pretty"],
            "state": resolved["state"],
            "city": resolved["city"],
            "carrier_code": state.get("carrier_code", "tmobile"),
            "carrier": resolved["carrier"],
            "imsi": resolved["imsi"],
            "iccid": resolved["iccid"],
            "imei": resolved["imei"],
            "network_mode": state.get("network_mode", "LTE"),
            "signal_level": state.get("signal_level", 4),
            "webhook_url": state.get("webhook_url", ""),
            "webhook_secret": state.get("webhook_secret", ""),
        },
        "carriers": list_carriers(),
    }


@app.get("/api/device/profiles", dependencies=[Depends(require_auth)])
async def api_device_profiles():
    state = load_state()
    active = _active_device_profile(state)
    cap = await asyncio.to_thread(detect_spoof_capability, active)
    return {
        "active_code": active.code,
        "active_profile": active.to_dict(),
        "overrides": state.get("device_overrides") or {},
        "profiles": list_device_profiles(),
        "spoof_capability": cap,
    }


class DeviceProfileApplyReq(BaseModel):
    profile_code: str
    overrides: Optional[dict] = None
    restart_avd: bool = True


@app.post("/api/device/profile", dependencies=[Depends(require_auth)])
async def api_device_profile_apply(req: DeviceProfileApplyReq):
    if carrier_lock.locked():
        raise HTTPException(status_code=409, detail="正在重启虚拟设备或切换配置，请稍候")
    async with carrier_lock:
        state = load_state()
        try:
            res = await asyncio.to_thread(
                apply_device_profile,
                req.profile_code,
                req.overrides,
                req.restart_avd,
                state.get("phone11", "default"),
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

        invalidate_screen_size_cache()
        state["device_profile"] = res["code"]
        state["device_overrides"] = req.overrides or {}
        save_state(state)
        await broadcast_event(
            {
                "type": "device_profile_updated",
                "profile": res["profile"],
                "capability": res["capability"],
            }
        )
        return {"ok": True, **res}


class KeyReq(BaseModel):
    key: str


@app.post("/api/device/key", dependencies=[Depends(require_auth)])
async def api_device_key(req: KeyReq):
    await asyncio.to_thread(send_key, req.key)
    return {"ok": True, "key": req.key}


class TextReq(BaseModel):
    text: str
    mode: str = "paste"


@app.post("/api/device/text", dependencies=[Depends(require_auth)])
async def api_device_text(req: TextReq):
    return await asyncio.to_thread(send_text, req.text, req.mode)


@app.get("/api/device/clipboard", dependencies=[Depends(require_auth)])
async def api_device_clipboard():
    txt = await asyncio.to_thread(get_clipboard)
    return {"ok": True, "text": txt, "length": len(txt)}


class LaunchReq(BaseModel):
    app: str


@app.post("/api/device/launch", dependencies=[Depends(require_auth)])
async def api_device_launch(req: LaunchReq):
    try:
        res = await asyncio.to_thread(launch_app, req.app)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return res


@app.get("/api/device/screenshot", dependencies=[Depends(require_auth)])
async def api_screenshot():
    data = await asyncio.to_thread(capture_jpeg_frame, 1080, 92)
    if not data:
        raise HTTPException(status_code=503, detail="Device screen unavailable")
    return Response(content=data, media_type="image/jpeg")


# ---------- Carrier & US Phone Simulation ----------


class CarrierPreviewReq(BaseModel):
    phone: str
    carrier: Optional[str] = None


@app.post("/api/carrier/preview", dependencies=[Depends(require_auth)])
async def api_carrier_preview(req: CarrierPreviewReq):
    try:
        dev_profile = _active_device_profile()
        return resolve_us_number(
            req.phone,
            carrier_override=req.carrier or None,
            tac_prefixes=dev_profile.tac_prefixes,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class CarrierApplyReq(BaseModel):
    phone: str
    carrier: Optional[str] = None
    network_mode: str = "LTE"
    signal_level: int = 4
    restart_avd: bool = True


@app.post("/api/carrier/apply", dependencies=[Depends(require_auth)])
async def api_carrier_apply(req: CarrierApplyReq):
    if carrier_lock.locked():
        raise HTTPException(status_code=409, detail="正在切换运营商并重启虚拟基带，请稍候")
    async with carrier_lock:
        dev_profile = _active_device_profile()
        try:
            res = await asyncio.to_thread(
                apply_carrier_profile,
                req.phone,
                req.carrier or None,
                req.network_mode,
                req.signal_level,
                req.restart_avd,
                dev_profile.tac_prefixes,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

        state = load_state()
        state["phone11"] = res["phone11"]
        state["carrier_code"] = res["carrier"]["code"]
        state["network_mode"] = req.network_mode
        state["signal_level"] = req.signal_level
        state["no_sim"] = False
        save_state(state)
        await broadcast_event({"type": "carrier_updated", "profile": res})
        return {"ok": True, "profile": res}


class NoSimReq(BaseModel):
    no_sim: bool = True
    restart_avd: bool = True


@app.post("/api/carrier/nosim", dependencies=[Depends(require_auth)])
async def api_carrier_nosim(req: NoSimReq):
    if carrier_lock.locked():
        raise HTTPException(status_code=409, detail="正在重启虚拟设备，请稍候")
    async with carrier_lock:
        try:
            res = await asyncio.to_thread(set_no_sim_mode, req.no_sim, req.restart_avd)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
        state = load_state()
        state["no_sim"] = req.no_sim
        save_state(state)
        await broadcast_event({"type": "carrier_updated", "no_sim": req.no_sim})
        return {"ok": True, **res}


class SignalReq(BaseModel):
    signal_level: int = 4
    data_state: str = "home"


@app.post("/api/carrier/signal", dependencies=[Depends(require_auth)])
async def api_carrier_signal(req: SignalReq):
    res = await asyncio.to_thread(apply_runtime_signal, req.signal_level, req.data_state)
    state = load_state()
    state["signal_level"] = res["signal_level"]
    save_state(state)
    await broadcast_event({"type": "signal_updated", "signal_level": res["signal_level"]})
    return {"ok": True, **res}


# ---------- Bidirectional SMS & Mock External Platform ----------


class InboundSmsReq(BaseModel):
    sender: Optional[str] = None
    body: str


@app.post("/api/sms/inbound", dependencies=[Depends(require_auth)])
async def api_sms_inbound(req: InboundSmsReq):
    try:
        entry = await asyncio.to_thread(inject_inbound_sms, req.sender or "+14155550100", req.body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await broadcast_event({"type": "sms_inbound", "entry": entry})
    return {"ok": True, "entry": entry}


@app.post("/api/sms/webhook/inbound")
async def api_sms_webhook_inbound(
    request: Request,
    x_pixel_webhook_secret: Optional[str] = Header(default=None),
    x_access_token: Optional[str] = Header(default=None),
    pixel_auth: Optional[str] = Cookie(default=None),
):
    """External SMS platform webhook endpoint.
    Accepts JSON: {"from": "+1...", "body": "..."} or {"sender": "+1...", "text": "..."}."""
    state = load_state()
    expected_secret = state.get("webhook_secret", "")
    authed = _is_authed(None, x_access_token, pixel_auth) or (
        bool(expected_secret)
        and bool(x_pixel_webhook_secret)
        and secrets.compare_digest(x_pixel_webhook_secret, expected_secret)
    )
    if not authed:
        raise HTTPException(status_code=401, detail="Invalid webhook secret or access token")

    data = await request.json()
    sender = data.get("from") or data.get("sender") or "+14155550100"
    body = data.get("body") or data.get("text") or data.get("message") or ""
    if not str(body).strip():
        raise HTTPException(status_code=400, detail="Missing SMS body/text")
    entry = await asyncio.to_thread(inject_inbound_sms, str(sender), str(body))
    await broadcast_event({"type": "sms_inbound", "entry": entry})
    return {"ok": True, "entry": entry}


class WebhookConfigReq(BaseModel):
    webhook_url: str
    webhook_secret: str = ""


@app.post("/api/sms/webhook-config", dependencies=[Depends(require_auth)])
async def api_sms_webhook_config(req: WebhookConfigReq):
    state = load_state()
    state["webhook_url"] = req.webhook_url.strip()
    state["webhook_secret"] = req.webhook_secret.strip()
    save_state(state)
    return {
        "ok": True,
        "webhook_url": state["webhook_url"],
        "webhook_secret": state["webhook_secret"],
    }


@app.get("/api/sms/history", dependencies=[Depends(require_auth)])
async def api_sms_history():
    state = load_state()
    android_rows = await asyncio.to_thread(query_android_sms)
    return {
        "history": state.get("sms_history", []),
        "mock_platform_received": state.get("mock_platform_received", []),
        "android_sms_count": len(android_rows),
        "webhook_url": state.get("webhook_url", ""),
        "webhook_secret": state.get("webhook_secret", ""),
    }


@app.post("/api/mock-platform/receive")
async def api_mock_platform_receive(
    request: Request,
    x_pixel_webhook_secret: Optional[str] = Header(default=None),
):
    """Built-in mock external SMS platform receiver for verifying outbound forwarding end-to-end."""
    client_ip = request.client.host if request.client else ""
    state = load_state()
    expected_secret = state.get("webhook_secret", "")
    if client_ip not in ("127.0.0.1", "::1") and not (
        expected_secret
        and x_pixel_webhook_secret
        and secrets.compare_digest(x_pixel_webhook_secret, expected_secret)
    ):
        raise HTTPException(status_code=401, detail="Forbidden")

    payload = await request.json()
    record = {
        "received_at": int(time.time() * 1000),
        "payload": payload,
    }
    state["mock_platform_received"] = ([record] + state.get("mock_platform_received", []))[:100]
    save_state(state)
    await broadcast_event({"type": "mock_webhook_received", "record": record})
    return {"ok": True, "accepted": True, "provider": "pixel-demo-mock-sms-platform"}


# ---------- Virtual Camera, QR Injection & Live Screen-Crop Stream ----------


def _save_camera_image(im: Image.Image) -> bytes:
    CAMERA_IMG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CAMERA_IMG.with_suffix(".tmp.png")
    rgb = im.convert("RGB")
    rgb.save(tmp, format="PNG")
    tmp.replace(CAMERA_IMG)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


@app.post("/api/camera/upload", dependencies=[Depends(require_auth)])
async def api_camera_upload(file: UploadFile = File(...)):
    raw = await file.read()
    if not raw or len(raw) > 15 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="图片无效或超过 15MB")
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception:
        raise HTTPException(status_code=400, detail="无法解析图片格式")
    jpg = await asyncio.to_thread(_save_camera_image, im)
    await asyncio.to_thread(camera_hub.push_frame, jpg, "static_upload", None, None, None)
    ts = int(time.time() * 1000)
    await broadcast_event({"type": "camera_updated", "ts": ts, "source": file.filename})
    return {"ok": True, "ts": ts, "width": im.width, "height": im.height}


class QrGenReq(BaseModel):
    content: str


@app.post("/api/camera/qr", dependencies=[Depends(require_auth)])
async def api_camera_qr(req: QrGenReq):
    content = req.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="二维码内容不能为空")
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=14,
        border=6,
    )
    qr.add_data(content)
    qr.make(fit=True)
    im = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    jpg = await asyncio.to_thread(_save_camera_image, im)
    await asyncio.to_thread(camera_hub.push_frame, jpg, "qr_generated", "qr_center", False, False)
    ts = int(time.time() * 1000)
    await broadcast_event({"type": "camera_updated", "ts": ts, "source": "qr_generated"})
    return {"ok": True, "ts": ts, "content_length": len(content)}


class CameraConfigReq(BaseModel):
    fit_mode: Optional[str] = None
    enhance_qr: Optional[bool] = None
    invert: Optional[bool] = None


@app.post("/api/camera/config", dependencies=[Depends(require_auth)])
async def api_camera_config(req: CameraConfigReq):
    st = await asyncio.to_thread(
        camera_hub.update_config, req.fit_mode, req.enhance_qr, req.invert
    )
    await broadcast_event({"type": "camera_status", "camera": st})
    return {"ok": True, "camera": st}


@app.post("/api/camera/frame", dependencies=[Depends(require_auth)])
async def api_camera_frame(
    request: Request,
    source: str = Query(default="http_stream"),
    fit_mode: Optional[str] = Query(default=None),
    enhance_qr: Optional[bool] = Query(default=None),
    invert: Optional[bool] = Query(default=None),
):
    raw = await request.body()
    if not raw or len(raw) > 4 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="帧数据为空或超过 4MB")
    res = await asyncio.to_thread(
        camera_hub.push_frame, raw, source, fit_mode, enhance_qr, invert
    )
    return {"ok": True, **res}


@app.get("/api/camera/status", dependencies=[Depends(require_auth)])
async def api_camera_status():
    return {"ok": True, "camera": camera_hub.get_status()}


@app.get("/api/camera/live.jpg", dependencies=[Depends(require_auth)])
async def api_camera_live_jpg():
    data = camera_hub.latest_jpeg
    if data:
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )
    if CAMERA_IMG.exists():
        return FileResponse(CAMERA_IMG, media_type="image/png", headers={"Cache-Control": "no-store"})
    raise HTTPException(status_code=404, detail="No camera frame")


@app.get("/api/camera/current.png", dependencies=[Depends(require_auth)])
async def api_camera_current():
    if camera_hub.latest_jpeg and camera_hub.active_streams > 0:
        return Response(
            content=camera_hub.latest_jpeg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )
    if CAMERA_IMG.exists():
        return FileResponse(CAMERA_IMG, media_type="image/png", headers={"Cache-Control": "no-store"})
    if camera_hub.latest_jpeg:
        return Response(
            content=camera_hub.latest_jpeg,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )
    raise HTTPException(status_code=404, detail="No camera frame")


@app.get("/api/camera/bridge-script", dependencies=[Depends(require_auth)])
async def api_camera_bridge_script():
    script_path = TOOLS_DIR / "screen_cam_bridge.py"
    if not script_path.exists():
        raise HTTPException(status_code=404, detail="screen_cam_bridge.py not found")
    return PlainTextResponse(
        content=script_path.read_text(encoding="utf-8"),
        media_type="text/x-python",
        headers={"Content-Disposition": 'attachment; filename="screen_cam_bridge.py"'},
    )


# ---------- WebSockets ----------


@app.websocket("/ws/camera")
async def ws_camera(ws: WebSocket):
    """Low-latency live camera frame ingest WebSocket.
    Accepts binary JPEG/PNG frames + JSON control messages from browser window capture
    or the local draggable transparent overlay tool (screen_cam_bridge.py)."""
    token = ws.query_params.get("token")
    hdr_tok = ws.headers.get("x-access-token")
    cookie_tok = ws.cookies.get("pixel_auth")
    if not _is_authed(token, hdr_tok, cookie_tok):
        await ws.close(code=4401)
        return
    await ws.accept()
    source = ws.query_params.get("source") or "live_ws"
    with camera_hub._state_lock:
        camera_hub.active_streams += 1
        camera_hub.source = source
    await broadcast_event({"type": "camera_status", "camera": camera_hub.get_status()})

    last_evt_ts = 0.0
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("bytes"):
                raw = msg["bytes"]
                if len(raw) <= 4 * 1024 * 1024:
                    await asyncio.to_thread(camera_hub.push_frame, raw, source, None, None, None)
                    now = time.monotonic()
                    if now - last_evt_ts >= 0.45:
                        last_evt_ts = now
                        await broadcast_event(
                            {"type": "camera_status", "camera": camera_hub.get_status()}
                        )
            elif msg.get("text"):
                try:
                    import json

                    ctrl = json.loads(msg["text"])
                except Exception:
                    continue
                ctype = ctrl.get("type")
                if ctype in ("hello", "config"):
                    if ctrl.get("source"):
                        source = str(ctrl["source"])[:40]
                    st = await asyncio.to_thread(
                        camera_hub.update_config,
                        ctrl.get("fit_mode"),
                        ctrl.get("enhance_qr"),
                        ctrl.get("invert"),
                    )
                    await ws.send_json({"type": "ack", "camera": st})
                    await broadcast_event({"type": "camera_status", "camera": st})
                elif ctype == "ping":
                    await ws.send_json({"type": "pong", "ts": int(time.time() * 1000)})
    except WebSocketDisconnect:
        pass
    finally:
        with camera_hub._state_lock:
            camera_hub.active_streams = max(0, camera_hub.active_streams - 1)
        await broadcast_event({"type": "camera_status", "camera": camera_hub.get_status()})


@app.websocket("/ws/screen")
async def ws_screen(ws: WebSocket):
    token = ws.query_params.get("token")
    cookie_tok = ws.cookies.get("pixel_auth")
    if not _is_authed(token, None, cookie_tok):
        await ws.close(code=4401)
        return
    await ws.accept()
    q = broadcaster.subscribe()

    async def sender_loop() -> None:
        while True:
            frame = await q.get()
            await ws.send_bytes(frame)

    async def receiver_loop() -> None:
        while True:
            msg = await ws.receive_json()
            mtype = msg.get("type")
            if mtype == "mouse":
                asyncio.create_task(
                    asyncio.to_thread(
                        send_mouse,
                        float(msg["x"]),
                        float(msg["y"]),
                        int(msg.get("buttons", 0)),
                    )
                )
            elif mtype == "tap":
                asyncio.create_task(
                    asyncio.to_thread(send_tap, float(msg["x"]), float(msg["y"]))
                )
            elif mtype == "swipe":
                asyncio.create_task(
                    asyncio.to_thread(
                        send_swipe,
                        float(msg["x1"]),
                        float(msg["y1"]),
                        float(msg["x2"]),
                        float(msg["y2"]),
                        int(msg.get("duration", 220)),
                    )
                )
            elif mtype == "key":
                asyncio.create_task(asyncio.to_thread(send_key, msg["key"]))
            elif mtype == "text":
                asyncio.create_task(asyncio.to_thread(send_text, str(msg.get("text", ""))))

    s_task = asyncio.create_task(sender_loop())
    r_task = asyncio.create_task(receiver_loop())
    try:
        done, pending = await asyncio.wait(
            [s_task, r_task], return_when=asyncio.FIRST_COMPLETED
        )
        for p in pending:
            p.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        s_task.cancel()
        r_task.cancel()
        broadcaster.unsubscribe(q)


@app.websocket("/ws/events")
async def ws_events(ws: WebSocket):
    token = ws.query_params.get("token")
    cookie_tok = ws.cookies.get("pixel_auth")
    if not _is_authed(token, None, cookie_tok):
        await ws.close(code=4401)
        return
    await ws.accept()
    q: asyncio.Queue = asyncio.Queue(maxsize=50)
    event_clients.add(q)
    try:
        while True:
            evt = await q.get()
            await ws.send_json(evt)
    except WebSocketDisconnect:
        pass
    finally:
        event_clients.discard(q)
