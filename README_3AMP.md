# 三路分频版固件（双 I2S / 3× MAX98357A）

新增 PlatformIO 环境：`esp32s3box_3amp`，使用 ESP32-S3 的两个 I2S 控制器驱动 3 个 MAX98357A：

| I2S | 引脚 | 功放 | 输出内容 |
|-----|------|------|----------|
| I2S0 | BCK=GPIO4, WS=GPIO5, DOUT=GPIO9 | 胸部 MAX98357A（1 个） | 单声道低频（≤220Hz，两声道都发低通信号，默认 L+R 混合模式可用） |
| I2S1 | BCK=GPIO6, WS=GPIO7, DOUT=GPIO8 | 左肩 MAX98357A（I2S1 左声道）、右肩 MAX98357A（I2S1 右声道） | 立体声高频（>220Hz），L→左肩、R→右肩 |

> 两个肩部 MAX98357A 的 BCK / WS / DIN 可并联在同一组 I2S1 总线上，按 MAX98357A 数据手册把 SD_MODE 分别配置为左声道 / 右声道（或使用模块的声道选择跳线/分压）。胸部功放使用默认 `(L+R)/2` 混合模式即可。

## 分频参数

- 分频点：`CROSSOVER_FREQ_HZ`（默认 `220`），2 阶互补滤波：
  - 胸部：两路低通求平均
  - 左右肩：各自输入 - 低通 = 高通，保留立体声 L/R
- 可以通过网页端「双频分频」开关实时开启/关闭（关闭时所有功放输出全频；开启时胸部低频 + 双肩高频）。
- 控制器：`CONTROL_PORT`（默认 `6669`），PC 端每秒发送 `CROSSOVER|1` 或 `CROSSOVER|0`。

## 版本识别与网页开关

- 3 路固件在设备发现消息中附加 `|3AMP|CROSSOVER`，ACK 返回 `OK|3AMP|CROSSOVER`。
- 单路旧固件保持 `SOUNDSTREAM_DISCOVERY|NAME|IP|PORT` 和 `OK`，被识别为 `classic`。
- 网页端根据设备返回的固件能力：
  - 显示背心版本（三路分频版 / 单路全频版）
  - 只有连接三路分频版背心时才允许打开「双频分频」开关；旧版背心会自动禁用并提示不支持
- 三路分频版由固件执行分频，PC 端会自动停止发送侧的 L/R 分频处理，避免二次分频。

## 编译 / 上传

```bash
pio run -e esp32s3box_3amp
pio run -e esp32s3box_3amp -t upload --upload-port COM5
```

或使用上传脚本：

```bat
upload_vest.bat COM5 3amp
```

## 注意

- 当前 PC 发送端抓到的是单声道并复制到左右声道，因此使用时左右肩会输出相同的高频内容；如果以后发送端改成真正立体声输入，固件已经会按 L/R 分别送到左右肩。
- 3 路固件保留 Wi-Fi 热点配网（`Vest-Setup-XXXX` → `http://192.168.4.1/`）。
- 引脚可在 `include/receiver_config.h` 中修改 `I2S1_BCK_IO / I2S1_WS_IO / I2S1_DO_IO`。
