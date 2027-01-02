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

# 烧录（USB）
upload_vest.bat COM6
upload_vest.bat COM6 3amp
upload_vest.bat COM6 test

# 无线 OTA（先通过 USB 烧入一次带 ArduinoOTA 的固件）
pio run -e esp32s3box_3amp -t upload --upload-port 192.168.31.173
pio run -e esp32s3box -t upload --upload-port 192.168.31.173
```

## 无线 OTA

- 固件已启用 `ArduinoOTA`（端口 3232，主机名 = 设备名，如 `Vest-2ADC`，目前未设密码；仅局域网使用）。
- **首次必须 USB 烧录**带 OTA 的固件，之后才能无线升级。OTA 只更新应用分区，不会清除 NVS/Wi-Fi 配网，也不擦除分区表。
- 必须选对固件环境：V2 三路板用 `esp32s3box_3amp`，V1 单路板用 `esp32s3box`；跨版本无线烧录会导致硬件外设不匹配。
- `pio run -t upload --upload-port <IP>` 检测到 IP 会自动切换到 `espota` 协议。
- macOS 上如果 `pio` 报 `Sending invitation ... failed / Host Not Found`，通常是 pio 使用的 Python 缺少「本地网络」权限，直接用系统 Python 调 `espota.py`：

```bash
/usr/bin/python3 ~/.platformio/packages/framework-arduinoespressif32/tools/espota.py \
  -i 192.168.31.173 -p 3232 \
  -f .pio/build/esp32s3box_3amp/firmware.bin
```

- OTA 成功后会打印进度并退出码 0；`Waiting for result ... '512'` 只是 TCP 尾包分片，会继续收到 `OK`/正常结束，不要提前 kill 进程。
- 当前设备 IP 可在 App 设备卡片或 UDP 6667 发现广播中查看。

## 约束

- ESP32-S3 只支持 2.4GHz Wi-Fi；`WiFi.setSleep(false)` 在连接和重连后必须保持。
- 固件网络循环不能阻塞在 I2S 写入上，播放由独立 `audioPlaybackTask` 完成。
- 固件 ACK 必须从绑定端口 6666 发回，否则会被 PC 防火墙过滤。
- 修改协议需同步更新 `sound_sender.py` 解析、`FLASHING.md` 与 `ARCHITECTURE.md`。
- 固件 ACK 格式：`OK|3AMP|CROSSOVER|0.3|<rssi_dbm>|<buffersAvailable>`（旧版 `OK|CLASSIC||0.3` 兼容）；PC 端解析 RTT、RSSI、缓冲水位。
- V2 运行控制（UDP 6669）：`CROSSOVER|<0/1>|<freq_hz>` 和 `GAINS|<chest_pct>|<shoulder_pct>`；`freq` 限制 60–`SAMPLE_RATE*0.45`，增益 0–300%。
- 发送端默认 `queue_maxsize=64`，启动时以 3x 速率预填充接收端缓冲（稳定模式约 1.25s，低延迟模式约 0.08s，切换后需重启串流）。
- `sound_sender.send()` 会把 PCM 合并为固定 `PACKET_BYTES`（默认 512B）UDP 包，避免 loopback 小包造成高包率。
- 固件 UDP 收包循环只在循环开头调用 `parsePacket()`，禁止处理完再额外调用（会预取卡住 `NetworkUDP::rx_buffer`）；其它 `WiFiUDP` 读取后应 `clear()`。
- 不要提交 `include/receiver_config.h`、`.venv/`、`__pycache__/`、`.pio/`。
