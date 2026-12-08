# Pixel Live Demo Studio

基于 Linux KVM + Android Emulator 原生 gRPC（显存帧缓冲流 / 电容触控 / 双向剪贴板）+ Cuttlefish 同源 `modem_simulator` + `v4l2loopback` 虚拟摄像头的线上虚拟 Pixel 实机演示平台。

## 核心特性

- **单端口 HTTPS/WSS 实时控屏**：通过 Emulator 原生 gRPC `streamScreenshot` + `sendMouse` 推流与交互，毫秒级跟手触控，支持 `FLAG_SECURE` 界面（如 Google 登录页、谷歌验证器）不黑屏，单 TCP 端口无 WebRTC NAT 穿透难题。
- **官方 GMS + ARM64 转译**：基于官方 `android-34;google_apis_playstore;x86_64` 镜像，开箱支持 Google Play 商店、GMS 与 `libndk_translation` ARM64 应用运行。
- **美国手机号 → 运营商信号模拟**：根据输入的美国号码自动/手动匹配 T-Mobile (`310260`)、AT&T (`310410`)、Verizon (`311480`)、Mint、Boost、UScellular，自动生成对应 IMSI/ICCID/MSISDN 写入 `modem_simulator`，支持实时调节信号格数（0–4 格）及免重启一键关闭/恢复虚拟 SIM（纯 Wi-Fi 模式）。
- **短信双向 Webhook 桥接**：
  - 下行收短信：`POST /api/sms/webhook/inbound` 注入系统原生短信箱并弹出 Material You 通知（支持验证码一键复制）；
  - 上行发短信：自动监听 Android `content://sms` 外发记录并 HTTP POST 转发至自定义外部平台 Webhook（内置本地模拟接收端方便联调）。
- **热切换虚拟摄像头扫码**：通过 `v4l2loopback` + 持续管道推送 `640×480 YUYV` 居中适配画面，支持上传二维码图片或粘贴链接/`otpauth://` 文本实时生成高对比度二维码，不断流秒切。
- **双向无截断剪贴板**：支持超长文本、特殊符号与中文秒粘贴到手机，同时通过 gRPC `streamClipboard` / `getClipboard` 将手机内复制的地址与验证码一键取回电脑。

## 目录结构

```text
app/
├── adb_bridge.py       # Emulator 原生 gRPC (帧缓冲流/触控/双向剪贴板) + ADB 遥测
├── camera_feeder.py    # /dev/video0 无断流热切换虚拟摄像头守护进程 (640x480 竖屏居中适配)
├── carrier_db.py       # 美国运营商 MCC/MNC 库、NANPA 区号解析、Luhn IMEI/ICCID 与 3GPP BCD 编码
├── main.py             # FastAPI + WebSocket 控制台与 REST API 服务
├── modem_manager.py    # modem_simulator XML/NVRAM 管理与一键纯 Wi-Fi 无卡切换
└── sms_bridge.py       # 双向短信桥接与内置 Mock Webhook 接收器
static/
└── index.html          # 单页深色玻璃拟态 Pixel 线上演示控制台
deploy/
├── start-avd.sh        # Headless KVM AVD 启动脚本
└── systemd/            # pixel-camera / pixel-avd / pixel-console 服务模板
```

## 快速部署（Ubuntu 24.04 x86_64 + `/dev/kvm`）

1. **安装系统依赖与虚拟摄像头模块**
   ```bash
   sudo apt-get update
   sudo apt-get install -y openjdk-17-jdk-headless unzip curl jq ffmpeg \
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

## 短信外部平台 Webhook 接口

- **收短信（外部平台 → 虚拟 Pixel）**：
  - `POST /api/sms/webhook/inbound`
  - Header: `X-Pixel-Webhook-Secret: <your-secret>`
  - JSON: `{"from": "+14155550100", "body": "Your code is 123456"}`
- **发短信（虚拟 Pixel → 外部平台）**：
  - 在控制台「短信双向转发」页填入你的接收 Webhook URL，Pixel 内发出短信后将自动以 JSON POST 推送 `{event, uid, android_sms_id, from, to, body, timestamp, carrier}`。

## 已知边界说明

- 本项目面向常规线上软件演示、普通 GMS/Play 商店应用、虚拟相机扫码与模拟短信联调；
- 涉及真实物理 eUICC 安全芯片的 eSIM 激活、Google Constellation 运营商直连 SIM 鉴权及 Play Integrity 硬件级 `DEVICE`/`STRONG` 完整性校验需在真实物理 Pixel 设备上运行。
