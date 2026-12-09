# Android Live Demo Studio（原 Pixel Live Demo Studio）

基于 Linux KVM + Android Emulator 原生 gRPC（显存帧缓冲流 / 电容触控 / 双向剪贴板）+ Cuttlefish 同源 `modem_simulator` + `v4l2loopback` 低延迟虚拟摄像头的**多机型线上虚拟 Android 实机演示平台**。

## 核心特性

- **多机型切换与层次 2 系统指纹伪装（支持小米 / Redmi / Pixel / 三星）**：
  - 内置 `Xiaomi 14`（国行 `23127PN0CC` / 国际版 `23127PN0CG`）、`Xiaomi 15 Pro`（`24101PNB7C`）、`Redmi K70 Pro`（`23117RK66C`）、`Google Pixel 7 Pro` / `Pixel 8 Pro`、`Samsung Galaxy S24 Ultra` 预设，并支持自定义覆盖字段；
  - 动态同步 AVD 屏幕分辨率 / DPI / 内存、前端机身外观与触控坐标、品牌专属 Luhn 校验 IMEI TAC；
  - 配合 `deploy/setup-magisk-spoof.sh`（`rootAVD + Magisk resetprop`）在 Zygote 启动前（`/data/adb/post-fs-data.d/99-device-spoof.sh`）覆写全分区 `ro.product.*` 与 `ro.build.fingerprint`，让 `getprop`、`Build.*`、App 及 WebView 识别为目标小米机型。
- **实时本地窗口范围截图 + 桌面透明拖动小窗快捷扫码**：
  - 后端 `/ws/camera` + `camera_feeder.py` 本地 TCP 零落盘内存帧通道，毫秒级灌入 `/dev/video0`（支持扫码居中留白、竖屏铺满、高对比度增强、暗黑反色）；
  - **方式 A（网页零安装）**：控制台内置 `getDisplayMedia` 本地窗口/屏幕采集 + 可拖动缩放绿色取景框，边拖边扫；
  - **方式 B（桌面置顶透明小窗）**：运行本地 `tools/screen_cam_bridge.py`（Windows 支持高 DPI 鼠标穿透透明镂空框），直接把绿色取景框拖到微信、浏览器、PDF 任意二维码上方，实时推送至远程虚拟手机扫码；
  - 同时保留静态图片拖拽上传与文本/`otpauth://` 二维码现场生成。
- **单端口 HTTPS/WSS 实时控屏与双向剪贴板**：通过 Emulator 原生 gRPC `streamScreenshot` / `sendMouse` / `streamClipboard`，毫秒级触控且 `FLAG_SECURE` 界面不黑屏，分辨率自适应。
- **美国手机号 → 运营商信号模拟 & 短信双向 Webhook 桥接**：支持 T-Mobile / AT&T / Verizon / Mint / Boost / UScellular 模拟、信号热调、免重启纯 Wi-Fi 模式以及收发短信 Webhook 联调。

## 目录结构

```text
app/
├── adb_bridge.py       # Emulator 原生 gRPC (自适应分辨率推流/触控/双向剪贴板) + ADB 遥测
├── camera_feeder.py    # /dev/video0 守护进程 (支持 127.0.0.1:18555 零落盘实时帧 + 静态图热切)
├── carrier_db.py       # 美国运营商 MCC/MNC 库、NANPA 区号、多品牌 TAC IMEI 与 3GPP BCD 编码
├── device_manager.py   # 层次 2 机型切换器 (AVD config.ini + Magisk post-fs-data resetprop 注入与诊断)
├── device_profiles.py  # Pixel / Xiaomi / Redmi / Samsung 硬件规格与 Android 14 系统指纹预设库
├── main.py             # FastAPI + WebSocket 控制台 (/ws/screen, /ws/camera, /ws/events)
├── modem_manager.py    # modem_simulator XML/NVRAM 管理与一键纯 Wi-Fi 无卡切换
└── sms_bridge.py       # 双向短信桥接与内置 Mock Webhook 接收器
tools/
├── screen_cam_bridge.py     # 本地桌面透明可拖动扫码取景小窗 (Windows 高 DPI 镂空穿透)
├── requirements-bridge.txt  # 本地小窗轻量依赖 (pillow, websocket-client, mss)
└── start_cam_bridge.bat     # Windows 一键启动脚本
static/
└── index.html          # 单页深色玻璃拟态多机型演示控制台 (含网页窗口框选推流)
deploy/
├── start-avd.sh             # Headless KVM AVD 启动脚本
├── setup-magisk-spoof.sh    # 一键通过 rootAVD 为 Play 镜像启用 Magisk + resetprop 系统指纹注入
└── systemd/                 # pixel-camera / pixel-avd / pixel-console 服务模板
```

## 快速部署（Ubuntu 24.04 x86_64 + `/dev/kvm`）

1. **安装系统依赖与虚拟摄像头模块**
   ```bash
   sudo apt-get update
   sudo apt-get install -y openjdk-17-jdk-headless unzip curl jq ffmpeg git \
     v4l2loopback-dkms v4l-utils "linux-modules-extra-$(uname -r)" \
     python3-venv libgl1 libpulse0 libnss3 libxcomposite1 libxi6 libxtst6 openssl
   sudo modprobe videodev
   sudo modprobe v4l2loopback devices=1 video_nr=0 card_label=PixelCamera exclusive_caps=1
   ```

2. **安装 Android SDK 与系统镜像（`/opt/android-sdk`）**
   ```bash
   sdkmanager --install \
     "platform-tools" \
     "emulator" \
     "platforms;android-34" \
     "system-images;android-34;google_apis_playstore;x86_64"
   echo "no" | avdmanager create avd -n pixel_demo \
     -k "system-images;android-34;google_apis_playstore;x86_64" -d "pixel_7_pro" --force
   ```

3. **配置 Python 虚拟环境并编译 Emulator gRPC Proto**
   ```bash
   python3 -m venv /opt/pixel-demo/venv
   /opt/pixel-demo/venv/bin/pip install -r requirements.txt
   mkdir -p /opt/pixel-demo/app/proto
   /opt/pixel-demo/venv/bin/python -m grpc_tools.protoc \
     -I /opt/android-sdk/emulator/lib \
     --python_out=/opt/pixel-demo/app/proto \
     --grpc_python_out=/opt/pixel-demo/app/proto \
     /opt/android-sdk/emulator/lib/emulator_controller.proto
   touch /opt/pixel-demo/app/proto/__init__.py
   ```

4. **配置认证口令、TLS 证书并启动 systemd 服务**
   ```bash
   echo "PIXEL_ACCESS_TOKEN=$(openssl rand -hex 12)" > /opt/pixel-demo/auth.env
   chmod 600 /opt/pixel-demo/auth.env
   # 生成 /opt/pixel-demo/certs/server.key 与 server.crt 后启用 deploy/systemd/*.service
   ```

5. **启用层次 2 系统指纹伪装（让 `ro.product.*` / `Build.MODEL` 变为小米等机型）**
   ```bash
   sudo bash /opt/pixel-demo/deploy/setup-magisk-spoof.sh
   ```
   完成后，在 Web 控制台「📲 机型与系统指纹」中点击任意小米/Redmi/三星/Pixel 预设并重启 AVD，即可全系统生效。

## 本地透明拖动取景小窗使用（快捷扫码）

在自己的电脑（Windows / macOS / Linux）上：

```bash
pip install -r tools/requirements-bridge.txt
python tools/screen_cam_bridge.py --url https://<服务器IP>:8443 --token <你的访问口令>
```

- Windows 用户也可直接双击 `tools/start_cam_bridge.bat`，首次点击小窗右上角 `⚙` 填一次服务器地址与口令后会自动保存。
- 拖动顶部标题栏把透明绿框移到任意软件（微信、浏览器、PDF）的二维码上方，右下角可自由拖拽缩放大小；手机打开相机或扫码页即可秒扫。

## 已知边界说明

- 层次 2 机型伪装可完整修改硬件分辨率、品牌 IMEI TAC 与系统 `ro.product.*` / `ro.build.fingerprint` 属性，但底层仍运行原生 AOSP + GMS 界面（非小米闭源 HyperOS/MIUI ROM）；
- 涉及真实物理 eUICC 安全芯片的 eSIM 激活、运营商直连 SIM 鉴权及 Play Integrity 硬件级 `STRONG` 完整性校验需在真实物理设备上运行。
