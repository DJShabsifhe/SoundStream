/*
 * SoundStream / 拾聪 EMBRACING — Standalone Bluetooth A2DP Headphone Firmware
 *
 * Single MAX98357A, mono output. The MAX98357A default SD configuration mixes
 * (L+R)/2, so standard stereo A2DP audio plays correctly on one speaker/actuator.
 *
 * !!! HARDWARE REQUIREMENT !!!
 * This firmware uses Bluetooth Classic A2DP, which requires the ORIGINAL ESP32
 * (ESP32 / ESP32-WROOM-32 etc.). ESP32-S3 only has BLE and cannot act as an
 * A2DP sink. Use the esp32_bt PlatformIO environment with a Classic ESP32 board.
 *
 * Build:  pio run -e esp32_bt -t upload
 * Pair:   look for "Embracing Pulse" on your phone / computer and connect.
 */

#include <Arduino.h>
#include "AudioTools.h"
#include "BluetoothA2DPSink.h"

#if __has_include("bluetooth_config.h")
#include "bluetooth_config.h"
#endif

// Default configuration (override by creating include/bluetooth_config.h)
#ifndef BT_DEVICE_NAME
#define BT_DEVICE_NAME "Embracing Pulse"
#endif
#ifndef BT_I2S_BCK_IO
#define BT_I2S_BCK_IO 4
#endif
#ifndef BT_I2S_WS_IO
#define BT_I2S_WS_IO 5
#endif
#ifndef BT_I2S_DO_IO
#define BT_I2S_DO_IO 9
#endif
#ifndef BT_SAMPLE_RATE
#define BT_SAMPLE_RATE 44100
#endif
#ifndef BT_BITS_PER_SAMPLE
#define BT_BITS_PER_SAMPLE 16
#endif
#ifndef BT_CHANNELS
#define BT_CHANNELS 2
#endif
#ifndef BT_DMA_BUFFER_SIZE
#define BT_DMA_BUFFER_SIZE 512
#endif
#ifndef BT_DMA_BUFFER_COUNT
#define BT_DMA_BUFFER_COUNT 8
#endif
#ifndef BT_SERIAL_BAUD
#define BT_SERIAL_BAUD 115200
#endif

I2SStream i2s;
BluetoothA2DPSink a2dp_sink(i2s);

void setup() {
    Serial.begin(BT_SERIAL_BAUD);
    delay(100);
    Serial.println();
    Serial.println("========================================");
    Serial.println(" SoundStream Bluetooth Audio (A2DP Sink)");
    Serial.println("========================================");
    Serial.printf("Bluetooth name : %s\n", BT_DEVICE_NAME);
    Serial.printf("I2S pins       : BCK=%d, WS=%d, DO=%d\n",
                  BT_I2S_BCK_IO, BT_I2S_WS_IO, BT_I2S_DO_IO);
    Serial.printf("I2S format     : %d Hz, %d-bit, %d ch\n",
                  BT_SAMPLE_RATE, BT_BITS_PER_SAMPLE, BT_CHANNELS);

    // Configure the same MAX98357A I2S pins used by the Wi-Fi firmware.
    auto cfg = i2s.defaultConfig(TX_MODE);
    cfg.pin_bck = BT_I2S_BCK_IO;
    cfg.pin_ws = BT_I2S_WS_IO;
    cfg.pin_data = BT_I2S_DO_IO;
    cfg.sample_rate = BT_SAMPLE_RATE;
    cfg.bits_per_sample = BT_BITS_PER_SAMPLE;
    cfg.channels = BT_CHANNELS;
    cfg.buffer_size = BT_DMA_BUFFER_SIZE;
    cfg.buffer_count = BT_DMA_BUFFER_COUNT;
    i2s.begin(cfg);

    a2dp_sink.start(BT_DEVICE_NAME);
    Serial.println("Bluetooth A2DP sink started. Waiting for connection...");
}

void loop() {
    // A2DP audio runs in the Bluetooth task; nothing needed here.
    delay(1000);
}
