# 烧录指南

本文说明 SoundStream 固件的编译、烧录、配网和验证流程。

## 1. 固件版本与硬件

| 版本 | PlatformIO 环境 | 源码 | 硬件 |
|------|----------------|------|------|
| V1 单路全频 | `esp32s3box` | `src/main.cpp` | ESP32-S3 + 1 个 MAX98357A（I2S0） |
| V2 三路分频 | `esp32s3box_3amp` | `src/main.cpp`（`-DVEST_DUAL_I2S=1`） | ESP32-S3 + 3 个 MAX98357A（I2S0 胸部；I2S1 左右肩） |
| 震动测试 | `esp32s3_test` | `src/vibration_test.cpp` | 任意 ESP32-S3 + 1 个 MAX98357A，不联网 |
| 配网测试 | `esp32s3box_portal_test` | `src/main.cpp`（强制进入配网热点） | 仅开发测试用 |
| 蓝牙单机版 | `esp32_bt` | `src/bluetooth_headset.cpp` | 必须是初代 ESP32（带 Classic Bluetooth），ESP32-S3 不支持 A2DP |

### V2 接线（默认引脚）

| I2S | 信号 | ESP32-S3 引脚 | 功放 |
|-----|------|---------------|------|
| I2S0 | BCK / WS / DOUT | GPIO4 / GPIO5 / GPIO9 | 胸部 MAX98357A |
| I2S1 | BCK / WS / DOUT | GPIO6 / GPIO7 / GPIO8 | 左肩 MAX98357A、右肩 MAX98357A |

- 左右肩两个 MAX98357A 的 BCK、WS、DIN 并联到 I2S1 同一组总线上。
- 按 MAX98357A 数据手册设置 SD_MODE：一个选择左声道（左肩），一个选择右声道（右肩）；胸部功放使用默认 `(L+R)/2` 即可。
- 引脚可在 `include/receiver_config.h` 中修改 `I2S1_BCK_IO`、`I2S1_WS_IO`、`I2S1_DO_IO`。
- 三个功放建议使用独立、电流足够的 5V 电源，并与 ESP32-S3 共地；供电不足会导致重启或振动无力。
- V2 分频点为 `CROSSOVER_FREQ_HZ`（默认 220Hz）：胸部输出低通，左右肩输出高通。

## 2. 准备环境

### 2.1 PlatformIO

Windows 下已安装在：

```text
%USERPROFILE%\.platformio\penv\Scripts\pio.exe
```

并加入用户 PATH。新终端可直接运行 `pio --version` 检查；
若命令不存在，使用完整路径：

```powershell
& "$env:USERPROFILE\.platformio\penv\Scripts\pio.exe" --version
```

### 2.2 USB 驱动与数据线

- 使用支持数据传输的 USB 线，不能使用只能充电的线。
- ESP32-S3 原生 USB 口（VID_303A）在 Windows 10/11 下通常免驱。
- CH343 / CP210x / CH340 串口模块需安装对应驱动。
- 查看串口：

```powershell
[System.IO.Ports.SerialPort]::GetPortNames()
```

或在设备管理器「端口 (COM 和 LPT)」中查看，例如 `COM6`。

### 2.3 固件配置文件

`include/receiver_config.h` 不提交到 git，包含本机 Wi-Fi 和硬件引脚配置。
首次使用可从模板复制：

```powershell
Copy-Item include\receiver_config_example.h include\receiver_config.h
```

常用配置项：

```c
#define FIRMWARE_VERSION "0.3"   // 网页端显示的固件版本
const char* ssid = "";           // 留空：没有保存过 Wi-Fi 时直接进入配网热点
const char* password = "";       // 也可填写默认 2.4GHz Wi-Fi
#define CROSSOVER_FREQ_HZ 220    // V2 胸部/肩部分频点
#define CONTROL_PORT 6669        // V2 分频开关控制端口
```

注意：

- ESP32-S3 只支持 **2.4GHz Wi-Fi**，不要填写 5GHz 专属 SSID。
- 出货用固件建议把 `ssid` 和 `password` 留空，收到设备后用手机配网。
- 桌面本机开发可以保留默认 Wi-Fi，方便上电自动连接。

## 3. 编译与烧录

在项目根目录打开 PowerShell。

### 3.1 编译（可选检查）

```powershell
# V1
pio run -e esp32s3box

# V2 三路分频
pio run -e esp32s3box_3amp
```

编译产物位于：

```text
.pio/build/esp32s3box/firmware.bin
.pio/build/esp32s3box_3amp/firmware.bin
```

### 3.2 烧录命令

假设串口为 `COM6`：

```powershell
# V1 单路固件
pio run -e esp32s3box -t upload --upload-port COM6

# V2 三路分频固件
pio run -e esp32s3box_3amp -t upload --upload-port COM6

# 震动测试固件（不需要 Wi-Fi）
pio run -e esp32s3_test -t upload --upload-port COM6
```

也可以使用仓库自带脚本：

```bat
:: 自动检测串口并烧录 V1
upload_vest.bat

:: 指定串口并烧录 V1
upload_vest.bat COM6

:: 烧录 V2 三路分频固件
upload_vest.bat COM6 3amp

:: 烧录震动测试固件
upload_vest.bat COM6 test
```

`upload_vest.bat` 会检查 PlatformIO 和 `include\receiver_config.h`。
若电脑有多个 COM 口，需要把 `COMx` 作为第一个参数传入。

### 3.3 烧录失败时

- 串口被其他程序占用：关闭串口监视器、Arduino IDE、其他终端后重试。
- 端口连不上：按住开发板 BOOT 键，按一下 RST 键后松开 BOOT，再重新烧录。
- 确认选对了串口：多 USB 口开发板可能同时出现两个 COM 口，优先选择能正常烧录的 ESP32-S3 口。
- 确认硬件版本和固件匹配：V2 固件需要接好 I2S1；V1 固件只使用 I2S0。

## 4. 首次配网

V1、V2 固件共用同一套配网逻辑：

1. 烧录完成后设备重启。
2. 如果 NVS 中没有 Wi-Fi，且 `receiver_config.h` 的 `ssid` 为空，设备会进入配网模式。
3. 手机或电脑连接开放热点 `Vest-Setup-XXXX`（`XXXX` 是设备 MAC 后 4 位）。
4. 浏览器打开 **http://192.168.4.1/**。
5. 在列表中选 2.4GHz Wi-Fi，或手动输入 SSID，填写密码后点「保存并连接」。
6. 设备保存配置到 NVS 后自动重启并连接 Wi-Fi。

以后更换 Wi-Fi：

- 若旧 Wi-Fi 不可用，设备连接失败后会自动重新进入 `Vest-Setup-XXXX` 热点，无需重新烧录。
- 若想彻底清除已保存 Wi-Fi，可以擦除整片 Flash 后重新烧录：

```powershell
& "$env:USERPROFILE\.platformio\packages\tool-esptool\esptool.exe" --port COM6 erase_flash
pio run -e esp32s3box -t upload --upload-port COM6
```

> `erase_flash` 会清除固件和 NVS，需要重新烧录固件并重新配网。

## 5. 烧录后验证

### 指示状态

| 颜色 | 状态 |
|------|------|
| 绿 | Wi-Fi 已连接，空闲 |
| 蓝 | 正在接收音频并播放 |
| 橙 | 缓冲区满/配网模式 |
| 红 | Wi-Fi 未连接或异常 |

V1/V2 固件播放时蓝灯会保持稳定，不会在音频包间隙高频闪绿；停止播放约 350ms 后才会回到绿灯。

### 串口日志

V1/V2 固件使用原生 USB 串口输出日志：

```powershell
pio device monitor -p COM6 -b 115200
```

启动日志中可看到：

- 连接的 Wi-Fi SSID 和 IP 地址
- `Main I2S initialized` 或 `Chest I2S initialized` / `Shoulder I2S initialized`
- `Listening on UDP port 6666 for audio data`
- 发现协议端口 6667；V2 还会有 `Firmware crossover control enabled on UDP port 6669`

### 在网页端确认

1. 启动本地服务（Windows 可双击 `start_web.bat`，或运行 `python web_sender.py`）。
2. 打开 `http://localhost:6001`。
3. 点「扫描」或初始化流程里的「自动扫描」，添加设备。
4. 设备卡片会显示版本小标签和固件版本：
   - `V1` + `v0.3`：单路全频固件
   - `V2` + `v0.3`：三路分频固件
5. 选择音源（播放电脑声音选「系统回环」），点「开始」。
6. V2 背心会启用「双频分频」开关，可以实时切换胸部低频 + 左右肩高频；V1 上该开关禁用。

## 6. 升级 V2 前检查清单

- [ ] 胸部 MAX98357A 接 I2S0（GPIO4 / 5 / 9）
- [ ] 左右肩 MAX98357A 并联接 I2S1（GPIO6 / 7 / 8）
- [ ] 两个肩部功放 SD_MODE 分别设为左声道和右声道
- [ ] 功放 5V 供电电流足够，并与主板共地
- [ ] 使用 `upload_vest.bat COM6 3amp` 烧录
- [ ] 网页能看到 `V2` 标签，且分频开关可用
- [ ] 开启分频后，胸部低频、左右肩高频分别有输出
