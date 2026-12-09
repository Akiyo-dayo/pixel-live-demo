"""Manages Android Emulator modem_simulator XML/NVRAM files and AVD lifecycle."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Optional

from carrier_db import (
    CARRIERS,
    CarrierProfile,
    encode_ef_msisdn_record,
    resolve_us_number,
    swap_nibbles_bcd,
)

SDK_MODEM_DIR = Path(
    "/opt/android-sdk/system-images/android-34/google_apis_playstore/x86_64/data/misc/modem_simulator"
)
AVD_MODEM_DIR = Path("/root/.android/avd/pixel_demo.avd/modem_simulator")
ORIG_BACKUP_DIR = Path("/opt/pixel-demo/modem/orig_backup")
AVD_ENV_FILE = Path("/opt/pixel-demo/avd_env.conf")
ADB_BIN = "/opt/android-sdk/platform-tools/adb"
SERIAL = "emulator-5554"

# modem_nvram modem_technoloy codes: 2=WCDMA/HSPA, 4=LTE, 8=NR(5G)
NETWORK_MODE_MAP = {
    "5G": (8, 524288 | 4096 | 513),  # NR + LTE + legacy bitmask
    "LTE": (4, 4096 | 513),
    "HSPA": (2, 513),
}


def build_numeric_operator_xml() -> str:
    items = []
    for c in CARRIERS.values():
        items.append(
            f'        <item numeric="{c.numeric}">{c.alpha_long}={c.alpha_short}</item>'
        )
    joined = "\n".join(items)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<resources xmlns:xliff="urn:oasis:names:tc:xliff:document:1.2">\n'
        '    <add-resource name="numeric_to_operator" type="array"/>\n'
        '    <string-array name="numeric_to_operator">\n'
        f"{joined}\n"
        "    </string-array>\n"
        "</resources>\n"
    )


def patch_iccprofile_xml(
    template_xml: str,
    imsi: str,
    iccid: str,
    phone11: str,
    imei: Optional[str] = None,
) -> str:
    xml = template_xml
    # 1. Replace <CIMI>...</CIMI> (IMSI -> drives MCC/MNC & operator lookup)
    xml = re.sub(r"<CIMI>\d+</CIMI>", f"<CIMI>{imsi}</CIMI>", xml, count=1)

    # 2. Replace <CCID>...</CCID> (20-digit ICCID)
    xml = re.sub(r"<CCID>\d+</CCID>", f"<CCID>{iccid}</CCID>", xml, count=1)

    # 2b. Replace <CGSN>...</CGSN> if present in template (15-digit IMEI)
    if imei and "<CGSN>" in xml:
        xml = re.sub(r"<CGSN>\d+</CGSN>", f"<CGSN>{imei}</CGSN>", xml, count=1)

    # 3. Replace EF_ICCID SIMIO B0 swapped-nibble BCD bytes
    iccid_bcd = swap_nibbles_bcd(iccid)
    xml = re.sub(
        r'(<EF name="EF_ICCID"[^>]*>.*?<SIMIO cmd="B0"[^>]*>144,0,)[0-9A-Fa-f]+(</SIMIO>)',
        rf"\g<1>{iccid_bcd}\g<2>",
        xml,
        count=1,
        flags=re.DOTALL,
    )

    # 4. Replace EF_MSISDN SIMIO B2 record 1 (phone number)
    msisdn_hex = encode_ef_msisdn_record(phone11, record_len=28)
    xml = re.sub(
        r'(<EF name="EF_MSISDN"[^>]*>.*?<SIMIO cmd="B2" p1="1"[^>]*>144,0,)[0-9A-Fa-f]+(</SIMIO>)',
        rf"\g<1>{msisdn_hex}\g<2>",
        xml,
        count=1,
        flags=re.DOTALL,
    )
    return xml


AVD_CONFIG_INI = Path("/root/.android/avd/pixel_demo.avd/config.ini")


def _set_avd_gsm_modem(enabled: bool) -> None:
    if not AVD_CONFIG_INI.exists():
        return
    val = "yes" if enabled else "no"
    lines = AVD_CONFIG_INI.read_text(encoding="utf-8").splitlines()
    found = False
    new_lines = []
    for ln in lines:
        if ln.startswith("hw.gsmModem="):
            new_lines.append(f"hw.gsmModem={val}")
            found = True
        else:
            new_lines.append(ln)
    if not found:
        new_lines.append(f"hw.gsmModem={val}")
    AVD_CONFIG_INI.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def write_modem_files(
    phone11: str,
    imsi: str,
    iccid: str,
    network_mode: str = "LTE",
    imei: Optional[str] = None,
) -> None:
    _set_avd_gsm_modem(True)
    src_icc = ORIG_BACKUP_DIR / "iccprofile_for_sim0.xml"
    if not src_icc.exists():
        src_icc = SDK_MODEM_DIR / "iccprofile_for_sim0.xml"
    template_xml = src_icc.read_text(encoding="utf-8")
    patched_xml = patch_iccprofile_xml(
        template_xml, imsi=imsi, iccid=iccid, phone11=phone11, imei=imei
    )
    num_op_xml = build_numeric_operator_xml()

    tech_code, pref_mode = NETWORK_MODE_MAP.get(network_mode.upper(), (4, 4096 | 513))
    nvram_obj = {
        "instances": {
            "0": {
                "emergency_mode": False,
                "modem_technoloy": tech_code,
                "network_selection_mode": 0,
                "preferred_network_mode": pref_mode,
            }
        }
    }
    nvram_text = json.dumps(nvram_obj, indent="\t") + "\n"

    # Update both SDK template and AVD runtime directory
    for base in (SDK_MODEM_DIR, AVD_MODEM_DIR):
        (base / "etc" / "modem_simulator" / "files").mkdir(parents=True, exist_ok=True)
        (base / "etc" / "modem_simulator" / "files" / "numeric_operator.xml").write_text(
            num_op_xml, encoding="utf-8"
        )
        (base / "iccprofile_for_sim0.xml").write_text(patched_xml, encoding="utf-8")

    AVD_MODEM_DIR.mkdir(parents=True, exist_ok=True)
    (AVD_MODEM_DIR / "modem_nvram.json").write_text(nvram_text, encoding="utf-8")

    # Update AVD launcher env for -phone-number (and ensure NO_SIM=0 when SIM is enabled)
    AVD_ENV_FILE.write_text(f"PHONE_NUMBER={phone11}\nNO_SIM=0\n", encoding="utf-8")


def set_no_sim_mode(no_sim: bool = True, restart_avd: bool = False) -> dict:
    """Instantly power off cellular/SIM radio while keeping Wi-Fi online (zero reboot!),
    so Android/GMS treats the Pixel as a Wi-Fi-only device with no active SIM/carrier."""
    if no_sim:
        subprocess.run(
            [ADB_BIN, "-s", SERIAL, "shell", "cmd", "connectivity", "airplane-mode", "enable"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        time.sleep(1.0)
        subprocess.run(
            [ADB_BIN, "-s", SERIAL, "shell", "svc", "wifi", "enable"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        time.sleep(1.5)
    else:
        subprocess.run(
            [ADB_BIN, "-s", SERIAL, "shell", "cmd", "connectivity", "airplane-mode", "disable"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        time.sleep(1.5)
    return {"no_sim": no_sim, "boot_secs": 0.0}


def apply_runtime_signal(signal_level: int = 4, data_state: str = "home") -> dict:
    lvl = max(0, min(4, int(signal_level)))
    cmds = [
        [ADB_BIN, "-s", SERIAL, "emu", "gsm", "voice", "home"],
        [ADB_BIN, "-s", SERIAL, "emu", "gsm", "data", data_state],
        [ADB_BIN, "-s", SERIAL, "emu", "gsm", "signal-profile", str(lvl)],
    ]
    results = []
    for cmd in cmds:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        results.append({"cmd": " ".join(cmd[-3:]), "rc": p.returncode, "out": p.stdout.strip()})
    return {"signal_level": lvl, "data_state": data_state, "results": results}


def apply_carrier_profile(
    raw_phone: str,
    carrier_override: Optional[str] = None,
    network_mode: str = "LTE",
    signal_level: int = 4,
    restart_avd: bool = True,
    tac_prefixes: Optional[list[str]] = None,
) -> dict:
    resolved = resolve_us_number(
        raw_phone,
        carrier_override=carrier_override,
        tac_prefixes=tac_prefixes,
    )
    write_modem_files(
        phone11=resolved["phone11"],
        imsi=resolved["imsi"],
        iccid=resolved["iccid"],
        network_mode=network_mode,
        imei=resolved.get("imei"),
    )

    boot_secs = None
    if restart_avd:
        subprocess.run(["systemctl", "restart", "pixel-avd.service"], check=True, timeout=45)
        t0 = time.monotonic()
        booted = False
        for _ in range(90):
            time.sleep(2)
            p = subprocess.run(
                [ADB_BIN, "-s", SERIAL, "shell", "getprop", "sys.boot_completed"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if p.returncode == 0 and p.stdout.strip() == "1":
                booted = True
                break
        boot_secs = round(time.monotonic() - t0, 1)
        if not booted:
            raise RuntimeError("重启虚拟 Pixel 超时，未检测到 sys.boot_completed=1")
        time.sleep(3)

    sig = apply_runtime_signal(signal_level=signal_level, data_state="home")
    resolved["network_mode"] = network_mode
    resolved["signal_level"] = signal_level
    resolved["boot_secs"] = boot_secs
    resolved["signal_apply"] = sig
    return resolved
