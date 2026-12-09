"""US Carrier database, NANPA area code resolver, Luhn IMEI/ICCID & 3GPP BCD encoders."""
from __future__ import annotations

import hashlib
import random
import re
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional


@dataclass(frozen=True)
class CarrierProfile:
    code: str
    name: str
    alpha_long: str
    alpha_short: str
    mcc: str
    mnc: str
    iccid_prefix: str
    spn: str
    default_network: str = "LTE"

    @property
    def numeric(self) -> str:
        return f"{self.mcc}{self.mnc}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["numeric"] = self.numeric
        return d


CARRIERS: Dict[str, CarrierProfile] = {
    "tmobile": CarrierProfile(
        code="tmobile",
        name="T-Mobile US",
        alpha_long="T-Mobile",
        alpha_short="TMOBILE",
        mcc="310",
        mnc="260",
        iccid_prefix="8901260",
        spn="T-Mobile",
        default_network="5G",
    ),
    "att": CarrierProfile(
        code="att",
        name="AT&T Mobility",
        alpha_long="AT&T",
        alpha_short="AT&T",
        mcc="310",
        mnc="410",
        iccid_prefix="8901410",
        spn="AT&T",
        default_network="5G",
    ),
    "verizon": CarrierProfile(
        code="verizon",
        name="Verizon Wireless",
        alpha_long="Verizon",
        alpha_short="VZW",
        mcc="311",
        mnc="480",
        iccid_prefix="8914800",
        spn="Verizon",
        default_network="5G",
    ),
    "mint": CarrierProfile(
        code="mint",
        name="Mint Mobile",
        alpha_long="Mint",
        alpha_short="Mint",
        mcc="310",
        mnc="240",
        iccid_prefix="8901240",
        spn="Mint",
        default_network="5G",
    ),
    "boost": CarrierProfile(
        code="boost",
        name="Boost Mobile",
        alpha_long="Boost Mobile",
        alpha_short="Boost",
        mcc="313",
        mnc="340",
        iccid_prefix="8901340",
        spn="Boost Mobile",
        default_network="5G",
    ),
    "uscellular": CarrierProfile(
        code="uscellular",
        name="UScellular",
        alpha_long="UScellular",
        alpha_short="USCC",
        mcc="311",
        mnc="580",
        iccid_prefix="8901580",
        spn="UScellular",
        default_network="LTE",
    ),
}

# Representative US NANPA Area Code -> (State/Region, Primary Metro, Default Carrier)
NPA_INFO: Dict[str, tuple[str, str, str]] = {
    "201": ("NJ", "Jersey City", "verizon"),
    "202": ("DC", "Washington", "verizon"),
    "206": ("WA", "Seattle", "tmobile"),
    "212": ("NY", "New York", "verizon"),
    "213": ("CA", "Los Angeles", "tmobile"),
    "214": ("TX", "Dallas", "att"),
    "215": ("PA", "Philadelphia", "verizon"),
    "305": ("FL", "Miami", "att"),
    "310": ("CA", "Los Angeles", "tmobile"),
    "312": ("IL", "Chicago", "att"),
    "323": ("CA", "Los Angeles", "tmobile"),
    "332": ("NY", "New York", "tmobile"),
    "347": ("NY", "New York", "tmobile"),
    "404": ("GA", "Atlanta", "att"),
    "408": ("CA", "San Jose", "tmobile"),
    "415": ("CA", "San Francisco", "tmobile"),
    "424": ("CA", "Los Angeles", "tmobile"),
    "425": ("WA", "Bellevue", "tmobile"),
    "469": ("TX", "Dallas", "att"),
    "503": ("OR", "Portland", "tmobile"),
    "510": ("CA", "Oakland", "tmobile"),
    "512": ("TX", "Austin", "att"),
    "617": ("MA", "Boston", "verizon"),
    "626": ("CA", "Pasadena", "tmobile"),
    "628": ("CA", "San Francisco", "tmobile"),
    "646": ("NY", "New York", "verizon"),
    "650": ("CA", "Silicon Valley", "tmobile"),
    "702": ("NV", "Las Vegas", "tmobile"),
    "713": ("TX", "Houston", "att"),
    "718": ("NY", "New York", "verizon"),
    "720": ("CO", "Denver", "tmobile"),
    "737": ("TX", "Austin", "att"),
    "786": ("FL", "Miami", "att"),
    "818": ("CA", "Los Angeles", "tmobile"),
    "832": ("TX", "Houston", "att"),
    "858": ("CA", "San Diego", "att"),
    "917": ("NY", "New York", "verizon"),
    "929": ("NY", "New York", "tmobile"),
    "949": ("CA", "Orange County", "verizon"),
    "972": ("TX", "Dallas", "att"),
}

# Authentic Google Pixel TAC prefixes (8 digits)
PIXEL_TACS = [
    "35552511",  # Pixel 8 Pro
    "35847631",  # Pixel 8
    "35197954",  # Pixel 7 Pro
    "35361855",  # Pixel 8a
]


def normalize_us_phone(raw: str) -> str:
    """Normalize input to 11-digit NANP string starting with '1', e.g. '14155550199'."""
    digits = re.sub(r"\D+", "", raw or "")
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return digits
    raise ValueError(f"无效的美国手机号（需为 10 位号码或 +1 开头的 11 位号码）: {raw!r}")


def format_us_phone_e164(digits11: str) -> str:
    return f"+{digits11}"


def format_us_phone_pretty(digits11: str) -> str:
    return f"+1 ({digits11[1:4]}) {digits11[4:7]}-{digits11[7:11]}"


def luhn_check_digit(partial: str) -> str:
    total = 0
    # Compute check digit for appending at the end
    rev = partial[::-1]
    for idx, ch in enumerate(rev):
        n = int(ch)
        if idx % 2 == 0:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return str((10 - (total % 10)) % 10)


def generate_device_imei(
    seed: Optional[str] = None,
    tac_prefixes: Optional[List[str]] = None,
) -> str:
    rng = random.Random(seed) if seed else random.SystemRandom()
    pool = tac_prefixes if tac_prefixes else PIXEL_TACS
    tac = rng.choice(pool)
    snr = "".join(str(rng.randint(0, 9)) for _ in range(6))
    body14 = tac + snr
    return body14 + luhn_check_digit(body14)


def generate_pixel_imei(seed: Optional[str] = None) -> str:
    return generate_device_imei(seed=seed, tac_prefixes=PIXEL_TACS)


def generate_imsi(carrier: CarrierProfile, phone11: str) -> str:
    # Deterministic 15-digit IMSI derived from MCC+MNC + phone hash
    h = hashlib.sha256(f"imsi:{carrier.numeric}:{phone11}".encode()).hexdigest()
    digits = "".join(str(int(c, 16) % 10) for c in h)
    prefix = carrier.numeric  # 6 digits for US carriers
    return (prefix + digits)[:15]


def generate_iccid(carrier: CarrierProfile, phone11: str) -> str:
    # 20-digit ICCID with valid Luhn check digit
    h = hashlib.sha256(f"iccid:{carrier.iccid_prefix}:{phone11}".encode()).hexdigest()
    digits = "".join(str(int(c, 16) % 10) for c in h)
    body19 = (carrier.iccid_prefix + digits)[:19]
    return body19 + luhn_check_digit(body19)


def swap_nibbles_bcd(digits: str) -> str:
    """Encode digit string into 3GPP swapped-nibble hex (padded with F if odd)."""
    if len(digits) % 2 == 1:
        digits = digits + "F"
    out = []
    for i in range(0, len(digits), 2):
        out.append(digits[i + 1] + digits[i])
    return "".join(out).upper()


def encode_ef_msisdn_record(phone11: str, record_len: int = 28) -> str:
    """Encode EF_MSISDN (6F40) linear-fixed record (28 bytes = 56 hex chars).
    Layout: [Alpha ID (record_len - 14 bytes of 0x00 or 0xFF)] [BCD len] [TON/NPI=0x91] [BCD digits...] [0xFF padding]
    Matches Android modem_simulator format: 14 bytes alpha + 14 bytes dialing number data."""
    alpha_len = record_len - 14
    alpha_hex = "00" * alpha_len
    bcd_digits = swap_nibbles_bcd(phone11)
    # BCD length = 1 byte (TON/NPI) + len(bcd_digits)//2
    bcd_len = 1 + (len(bcd_digits) // 2)
    ton_npi = "91"  # International E.164
    num_section = f"{bcd_len:02X}{ton_npi}{bcd_digits}"
    # Pad dialing section to 14 bytes (28 hex chars) with FF
    num_section = num_section.ljust(28, "F")[:28]
    return (alpha_hex + num_section).upper()


def resolve_us_number(
    raw_phone: str,
    carrier_override: Optional[str] = None,
    tac_prefixes: Optional[List[str]] = None,
) -> dict:
    phone11 = normalize_us_phone(raw_phone)
    npa = phone11[1:4]
    state, city, default_carrier = NPA_INFO.get(npa, ("US", f"Area {npa}", "tmobile"))
    if carrier_override and carrier_override in CARRIERS:
        carrier = CARRIERS[carrier_override]
    else:
        # Deterministic pick if NPA not in table
        if npa not in NPA_INFO:
            idx = int(hashlib.md5(phone11.encode()).hexdigest(), 16) % 3
            default_carrier = ["tmobile", "att", "verizon"][idx]
        carrier = CARRIERS[default_carrier]

    return {
        "phone11": phone11,
        "e164": format_us_phone_e164(phone11),
        "pretty": format_us_phone_pretty(phone11),
        "npa": npa,
        "state": state,
        "city": city,
        "carrier": carrier.to_dict(),
        "imsi": generate_imsi(carrier, phone11),
        "iccid": generate_iccid(carrier, phone11),
        "imei": generate_device_imei(seed=phone11, tac_prefixes=tac_prefixes),
    }


def list_carriers() -> List[dict]:
    return [c.to_dict() for c in CARRIERS.values()]
