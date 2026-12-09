"""Multi-device hardware & Android Build fingerprint profiles (Pixel, Xiaomi, Redmi, Samsung, etc.)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional


@dataclass(frozen=True)
class DeviceProfile:
    code: str
    display_name: str
    brand: str
    manufacturer: str
    model: str
    market_name: str
    device: str
    product: str
    board: str
    hardware: str
    fingerprint: str
    build_id: str
    incremental: str
    security_patch: str
    display_id: str
    description: str
    screen_width: int
    screen_height: int
    lcd_density: int
    ram_mb: int
    tac_prefixes: List[str] = field(default_factory=list)
    bezel_style: str = "pixel"
    accent_color: str = "#4c8dff"
    camera_style: str = "punch_center"
    notes: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["aspect_ratio"] = round(self.screen_width / self.screen_height, 4)
        return d

    def build_props(self, serialno: Optional[str] = None) -> Dict[str, str]:
        """Return full set of Android ro.* properties for Magisk resetprop / adb root spoofing."""
        props: Dict[str, str] = {
            "ro.product.brand": self.brand,
            "ro.product.manufacturer": self.manufacturer,
            "ro.product.model": self.model,
            "ro.product.name": self.product,
            "ro.product.device": self.device,
            "ro.product.marketname": self.market_name,
            "ro.product.board": self.board,
            "ro.build.product": self.device,
            "ro.build.fingerprint": self.fingerprint,
            "ro.build.id": self.build_id,
            "ro.build.display.id": self.display_id,
            "ro.build.description": self.description,
            "ro.build.version.incremental": self.incremental,
            "ro.build.version.security_patch": self.security_patch,
            "ro.build.type": "user",
            "ro.build.tags": "release-keys",
            "ro.bootimage.build.fingerprint": self.fingerprint,
            "ro.system.build.fingerprint": self.fingerprint,
            "ro.system_ext.build.fingerprint": self.fingerprint,
            "ro.vendor.build.fingerprint": self.fingerprint,
            "ro.odm.build.fingerprint": self.fingerprint,
            "ro.product.build.fingerprint": self.fingerprint,
            "ro.vendor_dlkm.build.fingerprint": self.fingerprint,
        }
        for partition in ("system", "system_ext", "vendor", "odm", "product", "bootimage"):
            props[f"ro.product.{partition}.brand"] = self.brand
            props[f"ro.product.{partition}.manufacturer"] = self.manufacturer
            props[f"ro.product.{partition}.model"] = self.model
            props[f"ro.product.{partition}.name"] = self.product
            props[f"ro.product.{partition}.device"] = self.device
            props[f"ro.product.{partition}.marketname"] = self.market_name

        # Brand-specific auxiliary props read by apps & WebView/SDKs
        if self.brand.lower() in ("xiaomi", "redmi", "poco"):
            props["ro.miui.ui.version.name"] = "V816"
            props["ro.miui.ui.version.code"] = "15"
            props["ro.mi.os.version.name"] = "OS1.0"
            props["ro.mi.os.version.incremental"] = self.incremental
        elif self.brand.lower() == "samsung":
            props["ro.build.version.oneui"] = "60100"

        if serialno:
            props["ro.serialno"] = serialno
            props["ro.boot.serialno"] = serialno
        return props


DEVICE_PROFILES: Dict[str, DeviceProfile] = {
    "pixel_7_pro": DeviceProfile(
        code="pixel_7_pro",
        display_name="Google Pixel 7 Pro",
        brand="google",
        manufacturer="Google",
        model="Pixel 7 Pro",
        market_name="Pixel 7 Pro",
        device="cheetah",
        product="cheetah",
        board="cheetah",
        hardware="cheetah",
        fingerprint="google/cheetah/cheetah:14/AP2A.240805.005/12025142:user/release-keys",
        build_id="AP2A.240805.005",
        incremental="12025142",
        security_patch="2024-08-05",
        display_id="AP2A.240805.005",
        description="cheetah-user 14 AP2A.240805.005 12025142 release-keys",
        screen_width=1080,
        screen_height=2400,
        lcd_density=420,
        ram_mb=6144,
        tac_prefixes=["35197954", "35552511", "35847631"],
        bezel_style="pixel",
        accent_color="#4c8dff",
        notes="默认 Google Pixel 7 Pro 规格（平衡软件渲染性能，1080×2400）",
    ),
    "pixel_8_pro": DeviceProfile(
        code="pixel_8_pro",
        display_name="Google Pixel 8 Pro",
        brand="google",
        manufacturer="Google",
        model="Pixel 8 Pro",
        market_name="Pixel 8 Pro",
        device="husky",
        product="husky",
        board="husky",
        hardware="husky",
        fingerprint="google/husky/husky:14/AP2A.240905.003/12231197:user/release-keys",
        build_id="AP2A.240905.003",
        incremental="12231197",
        security_patch="2024-09-05",
        display_id="AP2A.240905.003",
        description="husky-user 14 AP2A.240905.003 12231197 release-keys",
        screen_width=1080,
        screen_height=2400,
        lcd_density=440,
        ram_mb=6144,
        tac_prefixes=["35552511", "35847631", "35361855"],
        bezel_style="pixel",
        accent_color="#4c8dff",
        notes="Google Pixel 8 Pro (husky) 旗舰指纹",
    ),
    "xiaomi_14": DeviceProfile(
        code="xiaomi_14",
        display_name="Xiaomi 14 (小米 14)",
        brand="Xiaomi",
        manufacturer="Xiaomi",
        model="23127PN0CC",
        market_name="Xiaomi 14",
        device="houji",
        product="houji",
        board="pineapple",
        hardware="qcom",
        fingerprint="Xiaomi/houji/houji:14/UKQ1.230804.001/OS1.0.42.0.UNCCNXM:user/release-keys",
        build_id="UKQ1.230804.001",
        incremental="OS1.0.42.0.UNCCNXM",
        security_patch="2024-08-01",
        display_id="UKQ1.230804.001",
        description="houji-user 14 UKQ1.230804.001 OS1.0.42.0.UNCCNXM release-keys",
        screen_width=1200,
        screen_height=2670,
        lcd_density=480,
        ram_mb=6144,
        tac_prefixes=["86429306", "86789106", "86104506"],
        bezel_style="xiaomi",
        accent_color="#ff6900",
        notes="小米 14 国行版 (houji / 23127PN0CC)，1200×2670 1.5K 屏与 Xiaomi TAC",
    ),
    "xiaomi_14_global": DeviceProfile(
        code="xiaomi_14_global",
        display_name="Xiaomi 14 Global (小米 14 国际版)",
        brand="Xiaomi",
        manufacturer="Xiaomi",
        model="23127PN0CG",
        market_name="Xiaomi 14",
        device="houji",
        product="houji_global",
        board="pineapple",
        hardware="qcom",
        fingerprint="Xiaomi/houji_global/houji:14/UKQ1.230804.001/OS1.0.17.0.UNCMIXM:user/release-keys",
        build_id="UKQ1.230804.001",
        incremental="OS1.0.17.0.UNCMIXM",
        security_patch="2024-08-01",
        display_id="UKQ1.230804.001",
        description="houji_global-user 14 UKQ1.230804.001 OS1.0.17.0.UNCMIXM release-keys",
        screen_width=1200,
        screen_height=2670,
        lcd_density=480,
        ram_mb=6144,
        tac_prefixes=["86429306", "86591206", "86832406"],
        bezel_style="xiaomi",
        accent_color="#ff6900",
        notes="小米 14 国际版 (23127PN0CG)，适配海外 GMS 与国际应用演示",
    ),
    "xiaomi_15_pro": DeviceProfile(
        code="xiaomi_15_pro",
        display_name="Xiaomi 15 Pro (小米 15 Pro)",
        brand="Xiaomi",
        manufacturer="Xiaomi",
        model="24101PNB7C",
        market_name="Xiaomi 15 Pro",
        device="haotian",
        product="haotian",
        board="sun",
        hardware="qcom",
        fingerprint="Xiaomi/haotian/haotian:14/UKQ1.240624.001/OS1.0.12.0.VOBCNXM:user/release-keys",
        build_id="UKQ1.240624.001",
        incremental="OS1.0.12.0.VOBCNXM",
        security_patch="2024-10-01",
        display_id="UKQ1.240624.001",
        description="haotian-user 14 UKQ1.240624.001 OS1.0.12.0.VOBCNXM release-keys",
        screen_width=1080,
        screen_height=2400,
        lcd_density=440,
        ram_mb=6144,
        tac_prefixes=["86914207", "86527807", "86429306"],
        bezel_style="xiaomi",
        accent_color="#ff6900",
        notes="小米 15 Pro (haotian / 24101PNB7C)，1080×2400 兼顾高流畅度",
    ),
    "redmi_k70_pro": DeviceProfile(
        code="redmi_k70_pro",
        display_name="Redmi K70 Pro (红米 K70 Pro)",
        brand="Redmi",
        manufacturer="Xiaomi",
        model="23117RK66C",
        market_name="Redmi K70 Pro",
        device="manet",
        product="manet",
        board="pineapple",
        hardware="qcom",
        fingerprint="Redmi/manet/manet:14/UKQ1.230804.001/OS1.0.21.0.UNMCNXM:user/release-keys",
        build_id="UKQ1.230804.001",
        incremental="OS1.0.21.0.UNMCNXM",
        security_patch="2024-08-01",
        display_id="UKQ1.230804.001",
        description="manet-user 14 UKQ1.230804.001 OS1.0.21.0.UNMCNXM release-keys",
        screen_width=1080,
        screen_height=2400,
        lcd_density=440,
        ram_mb=6144,
        tac_prefixes=["86342106", "86712306", "86429306"],
        bezel_style="redmi",
        accent_color="#ef4444",
        notes="Redmi K70 Pro (manet / 23117RK66C)",
    ),
    "galaxy_s24_ultra": DeviceProfile(
        code="galaxy_s24_ultra",
        display_name="Samsung Galaxy S24 Ultra",
        brand="samsung",
        manufacturer="samsung",
        model="SM-S928U",
        market_name="Galaxy S24 Ultra",
        device="e3q",
        product="e3qsqw",
        board="pineapple",
        hardware="qcom",
        fingerprint="samsung/e3qsqw/e3q:14/UP1A.231005.007/S928USQS3AXG8:user/release-keys",
        build_id="UP1A.231005.007",
        incremental="S928USQS3AXG8",
        security_patch="2024-08-01",
        display_id="UP1A.231005.007.S928USQS3AXG8",
        description="e3qsqw-user 14 UP1A.231005.007 S928USQS3AXG8 release-keys",
        screen_width=1080,
        screen_height=2340,
        lcd_density=420,
        ram_mb=6144,
        tac_prefixes=["35224861", "35901247", "35678912"],
        bezel_style="samsung",
        accent_color="#38bdf8",
        notes="三星 Galaxy S24 Ultra 美版 (SM-S928U)，19.5:9 硬朗直角机身",
    ),
}

DEFAULT_DEVICE_CODE = "pixel_7_pro"


def get_device_profile(code: Optional[str]) -> DeviceProfile:
    if code and code in DEVICE_PROFILES:
        return DEVICE_PROFILES[code]
    return DEVICE_PROFILES[DEFAULT_DEVICE_CODE]


def list_device_profiles() -> List[dict]:
    return [p.to_dict() for p in DEVICE_PROFILES.values()]


def build_effective_profile(
    code: Optional[str],
    overrides: Optional[dict] = None,
) -> DeviceProfile:
    """Return a DeviceProfile with optional custom overrides (brand/model/fingerprint/resolution)."""
    base = get_device_profile(code)
    if not overrides:
        return base
    data = asdict(base)
    str_fields = (
        "display_name",
        "brand",
        "manufacturer",
        "model",
        "market_name",
        "device",
        "product",
        "fingerprint",
        "build_id",
        "incremental",
        "security_patch",
        "display_id",
        "description",
    )
    for k in str_fields:
        val = overrides.get(k)
        if isinstance(val, str) and val.strip():
            data[k] = val.strip()
    for k, lo, hi in (
        ("screen_width", 540, 1600),
        ("screen_height", 960, 3400),
        ("lcd_density", 240, 640),
        ("ram_mb", 2048, 12288),
    ):
        val = overrides.get(k)
        if val is not None and str(val).strip() != "":
            try:
                iv = int(val)
                if lo <= iv <= hi:
                    data[k] = iv
            except (TypeError, ValueError):
                pass
    return DeviceProfile(**data)
