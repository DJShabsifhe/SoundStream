# 项目架构说明

SoundStream（拾聪 EMBRACING Stage Box v0.2）把电脑上的声音通过 Wi-Fi UDP 实时送到 ESP32-S3 振动背心。系统由 PC 端 Python 服务和 ESP32-S3 固件两部分组成，支持两类背心固件：V1 单路全频和 V2 三路分频。

## 1. 总体数据流

```text
┌────────────────────────── PC 端（Windows / macOS / Linux） ──────────────────────────┐
│                                                                                       │
│  系统声音 / 麦克风                                                                     │
│        │                                                                              │
│        ▼                                                                              │
│  sound_sender.py 音频采集                                                              │
│  ├─ WASAPI/系统回环（soundcard，低延迟可用即取）                                       │
│  └─ 或 PyAudio 麦克风                                                                  │
│        │ 单声道 int16 PCM                                                              │
│        ▼                                                                              │
│  process_audio_chunk()  增益 / 静音 / 兼容旧版 L/R 分频                                │
│        │ 立体声 16-bit PCM（当前输入单声道复制到 L/R）                                  │
│        ▼                                                                              │
│  每设备有界队列（Queue）──► device_sender_thread（按音频时长节拍发 UDP 包）             │
│        │ sendto 512/可变字节包                                                         │
│        ▼                                                                              │
│  UDP 6666 ────────────────────────────────────────────────────────────────────────┐   │
│                                                                                    │   │
│  device_sender_thread 同时接收 ACK（OK|VARIANT|CAPS|VERSION）                       │   │
│  计算 RTT / 5 秒滚动丢包 / 解析固件能力 & 版本                                       │   │
│                                                                                    │   │
│  每 1 秒向 UDP 6669 发送 CROSSOVER|1/0 控制 V2 固件分频                             │   │
│                                                                                    │   │
│  web_sender.py（Flask + Socket.IO :6001）                                           │   │
│  ├─ REST API：设备、音源、音量、分频、推流、扫描、配置                              │   │
│  ├─ Socket.IO /logs：audio_level ~30fps（含 72 频点频谱）                           │   │
│  │                    device_stats 2Hz、stream_status、devices_updated、日志         │   │
│  └─ static/ 前端：控制台、初始化向导、频谱、设备卡片、V1/V2/V0.3 标签                 │   │
│                                                                                    │   │
│  发现协议 UDP 6667  ◄──────────────────────────────────────────────────────────────┤   │
└────────────────────────────────────────────────────────────────────────────────────┼───┘
                                                                                     │
┌──────────────────────────── ESP32-S3 固件 ──────────────────────────────────────────┼───┐
│                                                                                    ▼   │
│  上电 → NVS 读取 Wi-Fi / 失败进入配网热点 → 关闭 Modem Sleep → 初始化 I2S           │   │
│        │                                                                               │
│        ├─ V1：I2S0 → 单路 MAX98357A（全频）                                            │   │
│        └─ V2：I2S0 → 胸部 MAX98357A（低通）；I2S1 → 左右肩 MAX98357A（高通 L/R 立体声）│   │
│        │                                                                               │   │
│  loopTask（网络循环）                                                                  │   │
│  ├─ UDP 6666 收包 → 环形缓冲（16 槽）→ 回 ACK（带版本/能力/固件版本）                  │   │
│  ├─ UDP 6667 发现广播/应答（附 |VARIANT|CAPS|VERSION）                                 │   │
│  ├─ UDP 6669 接收 CROSSOVER|1/0（仅 V2）                                               │   │
│  ├─ 1.2 秒无音频包 → 重建音频 UDP socket（防止 ICMP 后僵死）                           │   │
│  └─ NeoPixel 状态灯（绿/蓝/橙/红），蓝灯 350ms 防抖                                    │   │
│        │ 环形缓冲（互斥锁保护）                                                        │   │
│        ▼                                                                               │   │
│  audioPlaybackTask（独立 FreeRTOS 任务）                                               │   │
│  ├─ 弹出音频块                                                                         │   │
│  ├─ V2：2 阶互补滤波分频（低通→胸部单声道，高通→左右肩立体声）                        │   │
│  └─ 写入 I2S（阻塞写入自然限速，DMA 4×64 帧 = 32ms）                                   │   │
└────────────────────────────────────────────────────────────────────────────────────────┘
```

## 2. 仓库文件职责

| 路径 | 职责 |
|------|------|
| `sound_sender.py` | 音频采集、音源列举、音频处理、UDP 发送/ACK/RTT/统计、设备发现、配置持久化、CLI curses 界面 |
| `web_sender.py` | Flask + Flask-SocketIO 服务（默认 6001），复用 `sound_sender`；REST API、WebSocket 推送、频谱计算、分频开关与固件能力判断 |
| `static/index.html` | 单页界面：控制台视图与初始化向导 |
| `static/app.js` | 前端状态机、API 调用、Socket.IO 处理、频谱绘制、设备卡片和 V1/V2/版本标签逻辑 |
| `static/style.css` | 瑞士工业风样式（浅色纸面、深色顶栏/页脚、直角、无阴影卡片、LED 状态色） |
| `static/brand/` | 拾聪 EMBRACING 品牌 SVG 标识；`static/patent_bg.png` 为背景底纹 |
| `src/main.cpp` | V1/V2 主固件：Wi-Fi 配网、NVS、I2S、双路分频、UDP 收发、ACK、发现、控制、LED、播放任务 |
| `src/vibration_test.cpp` | 独立震动硬件测试固件，不联网，循环播放 60–500Hz 测试音 |
| `src/bluetooth_headset.cpp` | 蓝牙 A2DP 单机固件（仅初代 ESP32，单 MAX98357A 混音输出） |
| `include/receiver_config_example.h` | 固件配置模板；复制为 `include/receiver_config.h` 使用 |
| `include/bluetooth_config_example.h` | 蓝牙固件配置模板 |
| `platformio.ini` | PlatformIO 环境：`esp32s3box`、`esp32s3box_3amp`、`esp32s3_test`、调试/测试环境和 `esp32_bt` |
| `upload_vest.bat` | Windows 烧录脚本：自动检测 COM 口，支持 `test`、`3amp` 参数 |
| `start_web.bat` / `start_web.sh` | 一键创建 `.venv` 并启动 Web 服务 |
| `sender_config.json` | PC 端持久化配置：音频参数、设备列表、网络参数、UI 状态 |
| `discovery_emulator.py` | 无硬件时模拟设备发现协议 |
| `TODO.md` | 历史待办清单 |
| `FLASHING.md` | 烧录、配网、验证指南 |
| `ARCHITECTURE.md` | 本文档 |

> `include/receiver_config.h` 包含本机 Wi-Fi 凭据和硬件引脚，被 `.gitignore` 忽略，不要提交。

## 3. 网络协议

| 端口 | 协议 | 方向 | 内容 |
|------|------|------|------|
| 6001 | HTTP + WebSocket（Socket.IO `/logs`） | 浏览器 ↔ PC 服务 | 控制界面与实时数据 |
| 6666 | UDP | PC → 背心 | 原始立体声 16-bit PCM 音频包 |
| 6666 | UDP | 背心 → PC | ACK 文本，例如 `OK|3AMP|CROSSOVER|0.3` / `OK|CLASSIC||0.3`；旧固件为 `OK` |
| 6667 | UDP 广播/单播 | 双向 | 设备发现：`SOUNDSTREAM_DISCOVERY|NAME|IP|PORT|VARIANT|CAPS|VERSION` |
| 6669 | UDP | PC → 背心 | V2 分频开关控制：`CROSSOVER|1` / `CROSSOVER|0` |

### 音频包格式

- 采样率默认 8000Hz，16-bit 有符号小端；每个立体声帧 4 字节（L16 + R16）。
- 当前 PC 端采集为单声道，`process_audio_chunk()` 把它复制到 L/R 两声道。
- `sound_sender.send()` 按 `packet_bytes`（默认 512 字节 = 128 帧 = 16ms）切包；低延迟回环路径每个包直接对应一个采集块（通常约 10–14ms）。
- 固件环形缓冲有 16 个槽，单槽最大 512 字节；V2 分频在固件播放任务中对每个立体声帧执行。

### 设备发现与版本识别

- 旧格式（历史单路固件）：`SOUNDSTREAM_DISCOVERY|Vest-A1B2|192.168.31.10|6666`
- 当前格式：`SOUNDSTREAM_DISCOVERY|Vest-2ADC|192.168.31.144|6666|3AMP|CROSSOVER|0.3`
  - 第 5 段：`3AMP`（V2）或 `CLASSIC`（V1）
  - 第 6 段：能力列表，逗号分隔；V2 为 `CROSSOVER`，V1 为空
  - 第 7 段：`FIRMWARE_VERSION`
- 解析端对旧消息保持兼容：缺少字段时按 `classic`、无分频能力处理。
- ACK 同样携带这三项，因此开始推流后 0.5 秒内即可刷新网页上的版本、能力和固件版本标签。

## 4. PC 端（Python）架构

### 4.1 配置与全局状态（`sound_sender.py`）

- `DEFAULT_CONFIG` + `sender_config.json` 深度合并，`sanitize_config()` 校验参数范围。
- 配置包括：
  - `audio`: format、channels、rate、chunk、packet_bytes、volume_factor、muted、crossover_enabled、crossover_freq、audio_source、last_audio_device_name
  - `network`: socket_timeout、ack_timeout、queue_maxsize
  - `devices`: 设备列表（可带 `firmware`、`firmware_version`、`capabilities`、`crossover_supported` 元数据）
  - `logging` / `ui`
- 模块有大量全局状态（`DEVICES`、`VOLUME_FACTOR`、`AUDIO_SOURCE`、`CROSSOVER_ENABLED` 等），`web_sender.py` 直接复用并调用 `sync_globals_from_config()` / `save_config()`。

### 4.2 音频采集与处理

- `list_audio_devices()`：
  - PyAudio 枚举物理输入（麦克风）；
  - `soundcard.all_microphones(include_loopback=True)` 枚举系统扬声器回环，索引从 10000 开始（`LOOPBACK_INDEX_BASE`）。
- `SoundCardLoopbackStream`：
  - `read(frames)`：按固定帧数读取并转单声道 int16（兼容旧调用）；
  - `read_available()`：使用 `record(numframes=None)` 取当前可用数据，避免等待 32ms 采集块，降低延迟。
- `process_audio_chunk()`：
  - 计算 RMS/峰值、增益、静音、可视化下采样波形；
  - `crossover_enabled` 为旧版发送端 L=低频 / R=高频 兼容路径（V2 固件由固件自己分频，PC 端不会重复分频）；
  - 输出立体声 16-bit PCM。
- `audio_streaming_worker()`（位于 `web_sender.py`）：
  - 循环采集 → 处理 → `sound_sender.send()` 分发到设备队列；
  - 更新 1024 点频谱滚动窗口，使用 Hann 窗 FFT，映射到 50Hz–Nyquist 的 72 个对数频点；
  - 约 30fps 推送 `audio_level`，约 2Hz 推送 `device_stats`。

### 4.3 每设备发送线程与链路统计

`device_sender_thread(device)`：

- 每个设备独立 UDP socket + `Queue(maxsize=queue_maxsize)`。
- **节拍发送**：按每个包的实际音频时长 `(len(chunk)/4)/RATE` 安排下一次发送时间；等待期间用 `select` 及时读取 ACK，避免突发和排队。
- **ACK/RTT**：
  - ACK 数据解析为 `OK|VARIANT|CAPS|VERSION`；
  - 用最新在途时间戳计算 RTT（由于已节拍化，在途通常只有 1 个包），避免丢 ACK 后旧时间戳永久拉高 RTT；
  - 离线超过 1.5 秒才判定超时；重连时重置 RTT 和丢包窗口。
- **统计窗口**：5 秒滚动窗口计算丢包率（`window_sent` / `window_acked`），同时保留累计 `packets_sent/acked/dropped`。
- **固件控制**：每秒向 `device.ip:6669` 发送 `CROSSOVER|当前状态`，保证 V2 设备重启后状态同步。
- **异常恢复**：发送线程只负责网络，I2S 阻塞不会影响接收 ACK。

### 4.4 Web 后端（`web_sender.py`）

主要 REST API：

| 方法 | 路径 | 说明 |
|------|------|------|
| GET/PUT | `/api/config` | 读取/保存配置 |
| GET/POST | `/api/devices` | 设备列表/添加 |
| POST | `/api/devices/batch` | 批量添加发现设备 |
| PUT/DELETE | `/api/devices/<idx>` | 编辑/删除设备（保留发现元数据） |
| POST | `/api/devices/scan` | UDP 6667 扫描设备 |
| GET | `/api/devices/stats` | 实时链路与固件能力 |
| GET | `/api/audio-devices` | 可用音源 |
| POST | `/api/auto-setup` | 扫描设备 + 自动选择音源 |
| POST | `/api/stream/start` / `/api/stream/stop` | 启动/停止推流 |
| GET | `/api/stream/status` | 推流状态和 `crossover_supported` |
| POST | `/api/audio/volume` | 强度/静音 |
| POST | `/api/audio/crossover` | V2 分频开关/分频点；无 V2 设备时拒绝开启 |
| POST | `/api/noise-reduction` | 降噪开关（依赖 noisereduce） |
| POST | `/api/setup/complete` | 初始化完成标记 |

Socket.IO（命名空间 `/logs`）事件：

- `audio_level`：rms、peak、low_rms、high_rms、值数组、72 点频谱
- `device_stats`：每个设备的状态、RTT、丢包、丢帧、firmware/firmware_version/capabilities
- `stream_status`：推流状态、分频状态、音源、增益等
- `devices_updated`：设备列表
- `log_message`：日志

### 4.5 前端（`static/`）

- 单页流程：首次启动（`setup_completed=false`）显示初始化向导，之后控制台；「重新配置」可回到初始化。
- 控制台：音源选择、开始/停止、强度滑块、静音、双频分频开关、降噪开关、实时频谱/波形、设备卡片。
- 设备卡片：
  - 状态灯颜色与固件一致：灰待机、绿已连接、蓝播放、橙缓冲满、红未连接
  - 显示 RTT、丢包、丢帧
  - 版本小标签：`V1` 或 `V2`，以及固件版本（如 `v0.3`）
- 分频开关只有检测到 V2（`crossover` 能力）时才可开启；V1 自动禁用并提示。
- 频谱：浅底、细竖条（72 根，2–4px 宽，2px 垂直量化步进），零平滑零延迟；显示 220Hz 分频参考线。

## 5. 固件架构（`src/main.cpp`）

### 5.1 启动流程

1. 初始化串口、互斥锁、NeoPixel 状态灯。
2. 从 `Preferences`（NVS 命名空间 `soundstream`，键 `wifi_ssid` / `wifi_pass`）读取 Wi-Fi。
   - 没有 NVS 记录时尝试使用 `receiver_config.h` 的 `ssid/password`。
3. `connectWifi()`：
   - `WiFi.mode(WIFI_STA)`，`WiFi.setSleep(false)` 关闭 Modem Sleep；
   - `WiFi.begin()` 后再调用一次 `WiFi.setSleep(false)`，连接成功和重连成功后再次应用，避免 STA_START 事件恢复默认省电；
   - 连接失败则进入配网热点流程。
4. 配网热点流程：
   - 扫描附近 2.4GHz Wi-Fi；
   - 启动开放 AP `Vest-Setup-<MAC后4位>`；
   - DNS 劫持 + `WebServer` 80 端口页面；
   - 表单提交后保存 NVS，延迟 1.5 秒重启。
5. 初始化 I2S 通道、音频环形缓冲，创建 `audioPlaybackTask`。
6. 启动 UDP 6666 音频、6667 发现、可选 6669 控制，绿灯常亮。

### 5.2 I2S 与 V1/V2 音频路径

- 均使用新版 `driver/i2s_std.h` 标准模式 API，16-bit Philips 立体声，默认 8000Hz。
- 单通道配置：`I2S_DMA_BUF_COUNT=4`，`I2S_DMA_BUF_LEN=64` 帧，每路总 DMA 约 32ms。
- V1（未定义 `VEST_DUAL_I2S`）：
  - I2S0：GPIO4/5/9 → 单个 MAX98357A，直接输出音频块。
- V2（`-DVEST_DUAL_I2S=1`）：
  - I2S0：GPIO4/5/9 → 胸部 MAX98357A
  - I2S1：GPIO6/7/8 → 两个肩部 MAX98357A 并联（左/右声道选择）
  - 每个立体声帧 `(l, r)`：
    - 每声道 2 阶级联低通滤波（系数由 `CROSSOVER_FREQ_HZ` 和采样率计算）
    - `lpL2`、`lpR2` 为低通结果；高通 = 输入 − 低通
    - 胸部输出：`0.5 * (lpL2 + lpR2)`，单声道写入 I2S0 两声道
    - 肩部输出：`(l - lpL2, r - lpR2)`，写入 I2S1 左右声道
  - `firmware_crossover_enabled` 由 UDP 6669 `CROSSOVER|1/0` 控制：
    - 开启：执行上述分频
    - 关闭：胸部输出全频混音，双肩输出全频 L/R
    - 滤波器始终运行，切换时不会产生突变
  - 注意：当前 PC 端采集为单声道并复制到 L/R，所以左右肩内容相同；若以后 PC 端发送真正立体声，固件已按 L/R 独立输出。

### 5.3 播放任务与缓冲区

- `loopTask`（Arduino `loop()`）：
  - 只处理 Wi-Fi 状态、发现协议、控制 UDP、音频 UDP 接收/入队/ACK；
  - 不在网络任务里调用阻塞的 I2S 写，保证 ACK 和网络响应及时。
- 环形缓冲：16 槽 × 512 字节，互斥锁 `audioMutex` 保护；生产者在 `add_to_buffer()` 拷贝入队，消费者在 `sound_play()` 弹出到局部变量后释放锁再写 I2S。
- `audioPlaybackTask`：独立 FreeRTOS 任务（优先级 1，核心 1）：
  - 有数据即调用 `sound_play()`；`i2s_channel_write()` 阻塞写入自然按实时速率限速；
  - 无数据时短暂延时并触发 LED 回绿。
- LED 状态：
  - 初始化/连接/播放/缓冲满/未连接颜色来自 `receiver_config.h`
  - `set_led_color()` 用互斥锁保护，颜色不变时不重复刷新
  - 播放状态设置蓝灯后保持 350ms 防抖，音频包间隙不会高频闪绿

### 5.4 UDP 收发、ACK 与稳定性

- `udp.begin(6666)` 接收 PCM 包，每包校验 4 字节对齐，入环形缓冲成功后回复 ACK。
- ACK 通过同一绑定端口 6666 发回，避免 Windows 防火墙按源端口过滤。
- ACK 负载由宏生成：
  - V1：`OK|CLASSIC||0.3`
  - V2：`OK|3AMP|CROSSOVER|0.3`
- 音频 socket 看门狗：连续 1.2 秒没有音频包时 `udp.stop(); udp.begin(PORT)` 重建，处理 PC 发送端重启、源端口变化或 ICMP 异常后的 socket 僵死。
- 发现 socket 6667 独立，不影响音频路径。
- V2 控制 socket 6669 独立，解析 `CROSSOVER|1` / `CROSSOVER|0`。
- 设备名：`<DEVICE_NAME>-<WiFi MAC 后 4 位>`，如 `Vest-2ADC`。
- `receiver_config.h` 关键宏：端口、采样率、缓冲区数量/阈值、I2S0/I2S1 引脚、DMA、分频点、控制端口、LED 颜色/亮度、串口波特率、Wi-Fi 重连参数、固件版本。

### 5.5 调试构建

| 环境 | 说明 |
|------|------|
| `esp32s3box` | V1 正式固件，Serial 走 USB CDC（native USB） |
| `esp32s3box_3amp` | V2 正式固件，`-DVEST_DUAL_I2S=1` |
| `esp32s3box_dbg` | V1 + `DIAG_LOG`，Serial 走 UART0（CH343） |
| `esp32s3box_dbg_net` | V1 + `DIAG_LOG/DIAG_SILENT/DIAG_NET`，通过 UDP 6668 查询计数器（rx/ack/full/i2s_err/heap/avail/loops） |
| `esp32s3box_dbg_usb` | V1 + `DIAG_LOG`，Serial 走原生 USB CDC |
| `esp32s3box_portal_test` | 强制上电进入配网热点，用于测试配网页 |
| `esp32s3_test` | 独立震动测试固件 `vibration_test.cpp`，不联网 |
| `esp32_bt` | 蓝牙 A2DP 固件（仅初代 ESP32，支持 Classic Bluetooth） |

## 6. 延迟与稳定性设计

当前实时链路的关键设计：

- **低延迟采集**：系统回环使用 `record(numframes=None)` 取当前可用 PCM 块（约 10–14ms），不等待 32ms 固定块；采集循环无额外 sleep。
- **按音频时长节拍发送**：每个 UDP 包按自己的音频时长调度下一包，避免一次采集返回两块造成突发和背心端抖动。
- **网络与播放解耦**：固件网络循环永不阻塞在 I2S 写入上；I2S 写入在独立播放任务中执行，ACK 可以立即回复（实测 RTT 约 3–10ms）。
- **DMA 与环形缓冲**：每路 DMA 4×64 帧（约 32ms）；环形缓冲 16 槽；播放任务直接阻塞写入，按实时速率消费，不靠定时器追赶，避免缓冲越积越深。
- **ACK/RTT 稳定**：发送端用最新在途时间戳匹配 ACK，丢弃旧时间戳；离线超过 1.5 秒才判超时；5 秒滚动丢包窗口减少瞬时显示抖动。
- **Wi-Fi 省电关闭**：`WiFi.setSleep(false)` 在 STA 启动、连接成功和重连后都应用，避免 Modem Sleep 带来的 100–250ms 延迟尖峰与丢包。
- **socket 自愈**：音频 UDP 连续 1.2 秒无包时自动重建，解决 PC 端重新开始推流或源端口变化后的接收僵死。

最近一次 120 秒连续推流测试结果（V1 背心）：

- 状态采样全部为 `connected`，无断线日志
- 平均 RTT 约 6.0ms，P95 8.0ms，最大 11.1ms
- 丢包（5 秒窗口）平均约 0.1%，丢帧 0，队列满 0，采集读取警告 0

## 7. 已知限制与后续方向

- **立体声肩部**：固件已支持 I2S1 L/R 独立输出，但当前 PC 端采集仍为单声道并复制到 L/R，因此左右肩暂时输出相同内容；若要真正的左右声道立体声，需要将采集/协议升级为双声道。
- **Windows 回环延迟**：剩余端到端延迟主要来自 Windows 共享模式回环采集本身的缓冲；如仍有明显听感延迟，可进一步研究更低延迟的 WASAPI 独占/事件驱动采集。
- **V2 硬件验证**：V2 三路分频固件已编译并完成协议/能力链路验证（模拟设备），但三功放实物接线后仍需按 `FLASHING.md` 做一次实测。
- **配网安全**：配网热点为开放热点，仅用于本地首次配置，未做密码保护。
- **蓝牙固件**：仅适用于带 Classic Bluetooth 的初代 ESP32；ESP32-S3 只有 BLE，不能运行 A2DP 蓝牙音频。
- **单路 V1 分频**：网页端 V1 会自动禁用分频开关，V1 仅作为全频单路输出。
