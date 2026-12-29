# SoundStream / 拾聪 EMBRACING Stage Box v0.2

把电脑上的音乐、视频或麦克风声音，通过 Wi-Fi UDP 实时送到 ESP32-S3 振动背心。

项目包含：
- PC 端 Python 服务：音频采集、UDP 发送、设备发现、Flask + Socket.IO Web 控制端（默认 `http://localhost:6001`）
- ESP32-S3 固件：
  - **V1 单路全频**：1 个 I2S + 1 个 MAX98357A
  - **V2 三路分频**：2 个 I2S + 3 个 MAX98357A（胸部低频、左右肩高频立体声）
  - 支持 NVS 保存 Wi-Fi 与 `Vest-Setup-XXXX` 热点配网，换 Wi-Fi 无需重新烧录
- 辅助固件：震动测试固件、蓝牙 A2DP 单机固件（初代 ESP32）

## 文档

- [FLASHING.md](FLASHING.md) — 烧录、接线、配网、验证与排错指南
- [ARCHITECTURE.md](ARCHITECTURE.md) — 项目架构、协议、音频链路与稳定性设计
- [README_3AMP.md](README_3AMP.md) — V2 三路分频版接线与功能说明
- [README_BLUETOOTH.md](README_BLUETOOTH.md) — 蓝牙单机固件说明
- [PACKAGING.md](PACKAGING.md) — Electron 桌面单应用打包指南
- [agent.md](agent.md) — 开发/代理速查

## 快速开始

### 桌面应用（推荐给普通用户）

已内置 Electron 桌面壳与打包好的 Python 后端，用户无需安装 Python：

```powershell
cd desktop
npm install
npm run dist:win     # macOS: npm run dist:mac；Linux: npm run dist:linux
```

Windows 安装包输出：`desktop/release/EMBRACING Stage Box-0.2.0-win-x64.exe`
打包后双击打开即可，自动启动本地服务并显示界面。详见 [PACKAGING.md](PACKAGING.md)。

### 启动 PC 端服务（源码开发模式）

Windows 可双击 `start_web.bat`，或手动运行：

```bash
pip install -r requirements.txt
python web_sender.py
```

浏览器打开 `http://localhost:6001`。

### 烧录背心

```bat
:: V1 单路固件
upload_vest.bat COM6

:: V2 三路分频固件
upload_vest.bat COM6 3amp

:: 震动测试固件（无需 Wi-Fi）
upload_vest.bat COM6 test
```

首次使用可参考 `include/receiver_config_example.h` 创建 `include/receiver_config.h`；
`receiver_config.h` 含本机凭据与引脚配置，已被 git 忽略。

### 配网

设备没有保存 Wi-Fi 或连接失败时，会自动开启热点 `Vest-Setup-XXXX`。
手机/电脑连接该热点后访问 `http://192.168.4.1/`，选择 2.4GHz Wi-Fi 并保存密码即可。

## 目录结构

| 路径 | 说明 |
|------|------|
| `sound_sender.py` | 音频采集、发送、ACK/RTT、设备发现、配置持久化、CLI |
| `web_sender.py` | Flask + Socket.IO Web 服务、API、频谱计算、分频与能力判断 |
| `static/` | 单页 Web UI（HTML/CSS/JS）及品牌素材 |
| `src/main.cpp` | V1/V2 主固件（Wi-Fi 配网、I2S、分频、UDP、LED、播放任务） |
| `src/vibration_test.cpp` | 震动硬件测试固件 |
| `src/bluetooth_headset.cpp` | 蓝牙 A2DP 固件（仅经典 ESP32） |
| `platformio.ini` | PlatformIO 编译环境 |
| `include/receiver_config_example.h` | 固件配置模板 |
| `upload_vest.bat` | Windows 一键编译烧录脚本 |
| `sender_config.json` | PC 端持久化配置 |

## 版本与能力识别

固件在发现广播和 ACK 中携带版本信息：

- `V1`：`CLASSIC`
- `V2`：`3AMP` + `CROSSOVER`
- 固件版本：`FIRMWARE_VERSION`（默认 `0.3`）

Web 端设备卡片会显示 `V1` / `V2` 小标签和固件版本（如 `v0.3`）；
分频开关仅在连接 V2 背心时可用。
