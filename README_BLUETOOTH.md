# 蓝牙单机版固件（Bluetooth A2DP Headphone）

单颗 ESP32 + 单块 MAX98357A，直接当蓝牙音箱/耳机使用：手机或电脑通过蓝牙连接后，声音直接由 MAX98357A 推给振子/喇叭，不需要电脑端 `web_sender.py` 和 Wi-Fi。

## 重要硬件限制

- 蓝牙音频（A2DP）需要 **Classic Bluetooth（BR/EDR）**，只有 **初代 ESP32 / ESP32-WROOM-32** 系列支持。
- **ESP32-S3 只有 BLE，不支持 A2DP 音频**，不能直接烧录这版固件；如果当前主板是 ESP32-S3，需要换用 Classic ESP32 主板或外接蓝牙音频接收模块。
- 单块 MAX98357A 默认 SD 配置为 `(L+R)/2` 混合，所以直接输出标准立体声 I2S 即可在单个功放上播放。

## 编译与烧录

```bash
pio run -e esp32_bt
pio run -e esp32_bt -t upload
```

## 使用

1. 上电后串口会打印 `Bluetooth A2DP sink started`。
2. 手机/电脑蓝牙搜索并连接 **`Embracing Pulse`**。
3. 播放音频即可，声音直接输出到 MAX98357A。

## 配置

默认引脚与 Wi-Fi V1 硬件一致：`BCK=GPIO4`、`WS=GPIO5`、`DO=GPIO9`，采样率 44.1kHz/16-bit/立体声。
如需修改，复制 `include/bluetooth_config_example.h` 为 `include/bluetooth_config.h` 后调整。
