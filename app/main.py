"""FastAPI + WebSocket control plane for the Pixel Online Live Demo Platform."""
from __future__ import annotations

import asyncio
import io
import os
import secrets
import time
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
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from PIL import Image
from pydantic import BaseModel

from adb_bridge import (
    ClipboardWatcher,
    ScreenBroadcaster,
    capture_jpeg_frame,
    get_clipboard,
    get_device_info,
    launch_app,
    send_key,
    send_mouse,
    send_swipe,
    send_tap,
    send_text,
)
from carrier_db import list_carriers, resolve_us_number
from modem_manager import apply_carrier_profile, apply_runtime_signal, set_no_sim_mode
from sms_bridge import (
    OutboundSmsWatcher,
    inject_inbound_sms,
    load_state,
    query_android_sms,
    save_state,
)

BASE_DIR = Path("/opt/pixel-demo")
STATIC_DIR = BASE_DIR / "static"
CAMERA_IMG = BASE_DIR / "camera" / "current.png"
ACCESS_TOKEN = os.environ.get("PIXEL_ACCESS_TOKEN", "pixel-demo-token")

broadcaster = ScreenBroadcaster()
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


app = FastAPI(title="Pixel Live Demo Console", lifespan=lifespan)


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
            secure=True,
            max_age=86400 * 14,
        )
        return resp
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(content=html)


class LoginReq(BaseModel):
    token: str


@app.post("/api/auth/login")
async def auth_login(req: LoginReq, response: Response):
    if not secrets.compare_digest(req.token.strip(), ACCESS_TOKEN):
        raise HTTPException(status_code=401, detail="访问口令错误")
    response.set_cookie(
        key="pixel_auth",
        value=ACCESS_TOKEN,
        httponly=True,
        samesite="lax",
        secure=True,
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


# ---------- Device Status & Control ----------


@app.get("/api/status", dependencies=[Depends(require_auth)])
async def get_status():
    dev = await asyncio.to_thread(get_device_info)
    state = load_state()
    resolved = resolve_us_number(state["phone11"], carrier_override=state.get("carrier_code"))
    return {
        "device": dev,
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
            "network_mode": state.get("network_mode", "LTE"),
            "signal_level": state.get("signal_level", 4),
            "webhook_url": state.get("webhook_url", ""),
            "webhook_secret": state.get("webhook_secret", ""),
        },
        "carriers": list_carriers(),
    }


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
        return resolve_us_number(req.phone, carrier_override=req.carrier or None)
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
        try:
            res = await asyncio.to_thread(
                apply_carrier_profile,
                req.phone,
                req.carrier or None,
                req.network_mode,
                req.signal_level,
                req.restart_avd,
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


# ---------- Virtual Camera & QR Injection ----------


def _save_camera_image(im: Image.Image) -> None:
    CAMERA_IMG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CAMERA_IMG.with_suffix(".tmp.png")
    im.convert("RGB").save(tmp, format="PNG")
    tmp.replace(CAMERA_IMG)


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
    await asyncio.to_thread(_save_camera_image, im)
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
    await asyncio.to_thread(_save_camera_image, im)
    ts = int(time.time() * 1000)
    await broadcast_event({"type": "camera_updated", "ts": ts, "source": "qr_generated"})
    return {"ok": True, "ts": ts, "content_length": len(content)}


@app.get("/api/camera/current.png", dependencies=[Depends(require_auth)])
async def api_camera_current():
    if not CAMERA_IMG.exists():
        raise HTTPException(status_code=404, detail="No camera frame")
    return FileResponse(CAMERA_IMG, media_type="image/png", headers={"Cache-Control": "no-store"})


# ---------- WebSockets ----------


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
