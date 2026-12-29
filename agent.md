# SoundStream — 开发速查

当前项目：PC 端 Python 发送/控制服务 + ESP32-S3 振动背心固件（V1 单路、V2 三路分频）。

- 烧录/接线/配网：[FLASHING.md](FLASHING.md)
- 架构/协议/延迟设计：[ARCHITECTURE.md](ARCHITECTURE.md)
- V2 三路分频：[README_3AMP.md](README_3AMP.md)
- 蓝牙单机：[README_BLUETOOTH.md](README_BLUETOOTH.md)

## 关键入口

| 路径 | 作用 |
|------|------|
| `web_sender.py` | Flask + Socket.IO 服务，默认端口 6001 |
| `sound_sender.py` | 音频采集、UDP 发送、ACK/RTT、发现、配置 |
| `static/` | 单页 Web UI |
| `src/main.cpp` | V1/V2 固件（`-DVEST_DUAL_I2S=1` 为 V2 三路分频） |
| `platformio.ini` | PlatformIO 环境 |
| `include/receiver_config.h` | 本地私有配置（gitignore，不能提交） |

## 常用命令

```bash
# 启动 Web 服务
python web_sender.py

# 编译
pio run -e esp32s3box
pio run -e esp32s3box_3amp

# 烧录
upload_vest.bat COM6
upload_vest.bat COM6 3amp
upload_vest.bat COM6 test
```

## 约束

- ESP32-S3 只支持 2.4GHz Wi-Fi；`WiFi.setSleep(false)` 在连接和重连后必须保持。
- 固件网络循环不能阻塞在 I2S 写入上，播放由独立 `audioPlaybackTask` 完成。
- 固件 ACK 必须从绑定端口 6666 发回，否则会被 PC 防火墙过滤。
- 修改协议需同步更新 `sound_sender.py` 解析、`FLASHING.md` 与 `ARCHITECTURE.md`。
- 不要提交 `include/receiver_config.h`、`.venv/`、`__pycache__/`、`.pio/`。
