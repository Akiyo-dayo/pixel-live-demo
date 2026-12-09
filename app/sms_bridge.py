"""Bidirectional SMS Bridge (Inbound Webhook -> Emulator SMS, Outbound Android SMS -> External Webhook)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable, List, Optional

import httpx

ADB_BIN = os.environ.get("ADB_BIN", "/opt/android-sdk/platform-tools/adb")
SERIAL = os.environ.get("ANDROID_SERIAL", "emulator-5554")
BASE_DIR = Path(os.environ.get("PIXEL_DEMO_DIR", "/opt/pixel-demo"))
STATE_PATH = BASE_DIR / "data" / "state.json"

DEFAULT_STATE = {
    "device_profile": "pixel_7_pro",
    "device_overrides": {},
    "phone11": "14155550199",
    "carrier_code": "tmobile",
    "network_mode": "LTE",
    "signal_level": 4,
    "webhook_url": "https://127.0.0.1:8443/api/mock-platform/receive",
    "webhook_secret": "pixel-demo-webhook-secret",
    "last_seen_sms_id": 0,
    "sms_history": [],
    "mock_platform_received": [],
}


def load_state() -> dict:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            merged = dict(DEFAULT_STATE)
            merged.update(data)
            return merged
        except Exception:
            pass
    save_state(DEFAULT_STATE)
    return dict(DEFAULT_STATE)


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def query_android_sms() -> List[dict]:
    """Query Android's content://sms provider via adb shell."""
    p = subprocess.run(
        [
            ADB_BIN,
            "-s",
            SERIAL,
            "shell",
            "content",
            "query",
            "--uri",
            "content://sms",
            "--projection",
            "_id:type:address:body:date",
        ],
        capture_output=True,
        text=True,
        timeout=6,
    )
    if p.returncode != 0:
        return []
    rows = []
    # Format: Row: 0 _id=1, type=1, address=+14155550100, body=Hello..., date=1796724289586
    pattern = re.compile(
        r"Row:\s*\d+\s+_id=(\d+),\s*type=(\d+),\s*address=(.*?),\s*body=(.*),\s*date=(\d+)\s*$"
    )
    for line in p.stdout.splitlines():
        m = pattern.match(line.strip())
        if m:
            rows.append(
                {
                    "id": int(m.group(1)),
                    "type": int(m.group(2)),  # 1=inbox, 2=sent, 4=outbox, 6=queued
                    "address": m.group(3),
                    "body": m.group(4),
                    "date": int(m.group(5)),
                }
            )
    rows.sort(key=lambda r: r["id"])
    return rows


def inject_inbound_sms(sender: str, body: str) -> dict:
    """Inject an inbound SMS into Android Emulator via native `adb emu sms send`."""
    sender_clean = re.sub(r"[^0-9+]", "", sender.strip()) or "+14155550100"
    # Escape newlines for emulator console single-line command
    body_clean = body.replace("\r", " ").replace("\n", " ").strip()
    if not body_clean:
        raise ValueError("短信内容不能为空")

    p = subprocess.run(
        [ADB_BIN, "-s", SERIAL, "emu", "sms", "send", sender_clean, body_clean],
        capture_output=True,
        text=True,
        timeout=10,
    )
    ok = p.returncode == 0 and "OK" in p.stdout
    state = load_state()
    entry = {
        "uid": uuid.uuid4().hex[:12],
        "direction": "inbound",
        "from": sender_clean,
        "to": f"+{state.get('phone11', '14155550199')}",
        "body": body_clean,
        "timestamp": int(time.time() * 1000),
        "status": "delivered" if ok else "failed",
        "detail": (p.stdout + " " + p.stderr).strip(),
    }
    state["sms_history"] = ([entry] + state.get("sms_history", []))[:200]
    save_state(state)
    return entry


class OutboundSmsWatcher:
    """Watches Android content://sms for newly sent messages (type=2) and forwards them
    via HTTP POST to the configured external SMS platform webhook."""

    def __init__(self, on_event: Optional[Callable[[dict], Awaitable[None]]] = None) -> None:
        self.on_event = on_event
        self._task: Optional[asyncio.Task] = None
        self._stop = False
        self._seen_sent_ids: set[int] = set()
        self._initialized = False

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop = False
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        self._stop = True
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while not self._stop:
            try:
                rows = await asyncio.to_thread(query_android_sms)
                if not self._initialized:
                    for r in rows:
                        if r["type"] in (2, 4, 6):
                            self._seen_sent_ids.add(r["id"])
                    if rows:
                        state = load_state()
                        max_id = max(r["id"] for r in rows)
                        if max_id > state.get("last_seen_sms_id", 0):
                            state["last_seen_sms_id"] = max_id
                            save_state(state)
                    self._initialized = True
                else:
                    for r in rows:
                        if r["type"] == 2 and r["id"] not in self._seen_sent_ids:
                            self._seen_sent_ids.add(r["id"])
                            await self._forward_outbound(r)
            except asyncio.CancelledError:
                break
            except Exception:
                pass
            await asyncio.sleep(1.2)

    async def _forward_outbound(self, row: dict) -> None:
        state = load_state()
        webhook_url = state.get("webhook_url", "").strip()
        webhook_secret = state.get("webhook_secret", "")
        from_num = f"+{state.get('phone11', '14155550199')}"
        payload = {
            "event": "sms.outbound",
            "uid": uuid.uuid4().hex[:12],
            "android_sms_id": row["id"],
            "from": from_num,
            "to": row["address"],
            "body": row["body"],
            "timestamp": int(time.time() * 1000),
            "carrier": state.get("carrier_code", "tmobile"),
        }

        status_str = "captured_no_webhook"
        http_code = None
        resp_text = ""

        if webhook_url:
            try:
                async with httpx.AsyncClient(verify=False, timeout=8.0) as client:
                    resp = await client.post(
                        webhook_url,
                        json=payload,
                        headers={"X-Pixel-Webhook-Secret": webhook_secret},
                    )
                    http_code = resp.status_code
                    resp_text = resp.text[:300]
                    status_str = "forwarded" if 200 <= resp.status_code < 300 else f"webhook_http_{resp.status_code}"
            except Exception as ex:
                status_str = f"webhook_error: {ex}"

        entry = {
            "uid": payload["uid"],
            "direction": "outbound",
            "from": from_num,
            "to": row["address"],
            "body": row["body"],
            "timestamp": payload["timestamp"],
            "status": status_str,
            "webhook_url": webhook_url,
            "webhook_http_code": http_code,
            "webhook_response": resp_text,
        }
        # Re-read state so we don't clobber mock_platform_received written during our own POST
        state = load_state()
        state["last_seen_sms_id"] = max(state.get("last_seen_sms_id", 0), row["id"])
        state["sms_history"] = ([entry] + state.get("sms_history", []))[:200]
        save_state(state)

        if self.on_event:
            await self.on_event({"type": "sms_outbound", "entry": entry})
