/*
 * SoundStream / 拾聪 EMBRACING — Vibration Hardware Test Firmware
 *
 * Standalone MAX98357A test: does not need Wi-Fi or the PC sender.
 * Plays a repeating low-to-high tone sequence so you can confirm the
 * ESP32-S3 -> I2S -> MAX98357A -> vibration actuator path works.
 *
 * Build: pio run -e esp32s3_test
 * Upload: upload_vest.bat COMx test
 */

#include <Arduino.h>
#include <math.h>
#include <driver/i2s_std.h>
#include <Adafruit_NeoPixel.h>

#include "receiver_config.h"

#define TEST_SAMPLE_RATE 16000
#define TEST_AMPLITUDE 0.35f
#define TEST_FADE_MS 15
#define TEST_TONE_MS 1200
#define TEST_PAUSE_MS 700

static i2s_chan_handle_t tx_handle = NULL;
static Adafruit_NeoPixel pixel(NUM_PIXELS, NEOPIXEL_PIN, NEO_GRB + NEO_KHZ800);

static void setPixelColor(uint8_t r, uint8_t g, uint8_t b) {
    pixel.setPixelColor(0, pixel.Color(r, g, b));
    pixel.show();
}

static bool setupI2S() {
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG((int)I2S_NUM, I2S_ROLE_MASTER);
    chan_cfg.dma_desc_num = I2S_DMA_BUF_COUNT;
    chan_cfg.dma_frame_num = I2S_DMA_BUF_LEN;
    chan_cfg.auto_clear = true;

    esp_err_t err = i2s_new_channel(&chan_cfg, &tx_handle, NULL);
    if (err != ESP_OK) {
        Serial.printf("I2S channel alloc failed: %d\n", err);
        return false;
    }

    i2s_std_config_t std_cfg = {};
    std_cfg.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(TEST_SAMPLE_RATE);
    std_cfg.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(
        I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO);
    std_cfg.gpio_cfg.mclk = I2S_GPIO_UNUSED;
    std_cfg.gpio_cfg.bclk = I2S_BCK_IO;
    std_cfg.gpio_cfg.ws = I2S_WS_IO;
    std_cfg.gpio_cfg.dout = I2S_DO_IO;
    std_cfg.gpio_cfg.din = I2S_GPIO_UNUSED;

    err = i2s_channel_init_std_mode(tx_handle, &std_cfg);
    if (err != ESP_OK) {
        Serial.printf("I2S init failed: %d\n", err);
        return false;
    }

    err = i2s_channel_enable(tx_handle);
    if (err != ESP_OK) {
        Serial.printf("I2S enable failed: %d\n", err);
        return false;
    }

    return true;
}

static void playTone(float freq_hz, uint32_t duration_ms) {
    const int frames_per_buf = 256;
    int16_t buffer[frames_per_buf * 2];
    const float two_pi = 6.28318530718f;
    const float phase_inc = two_pi * freq_hz / (float)TEST_SAMPLE_RATE;
    const float amp = TEST_AMPLITUDE * 32767.0f;
    const uint32_t total_frames = (uint32_t)((uint64_t)TEST_SAMPLE_RATE * duration_ms / 1000ULL);
    const uint32_t fade_frames = (uint32_t)TEST_SAMPLE_RATE * TEST_FADE_MS / 1000UL;

    float phase = 0.0f;
    uint32_t sent = 0;

    while (sent < total_frames) {
        int n = (int)min((uint32_t)frames_per_buf, total_frames - sent);
        for (int i = 0; i < n; i++) {
            uint32_t frame = sent + (uint32_t)i;
            float env = 1.0f;
            if (fade_frames > 0) {
                if (frame < fade_frames) {
                    env = (float)frame / (float)fade_frames;
                } else if (total_frames - frame < fade_frames) {
                    env = (float)(total_frames - frame) / (float)fade_frames;
                }
            }
            int16_t sample = (int16_t)(sinf(phase) * amp * env);
            phase += phase_inc;
            if (phase >= two_pi) phase -= two_pi;
            buffer[2 * i] = sample;
            buffer[2 * i + 1] = sample;
        }

        size_t wrote = 0;
        i2s_channel_write(tx_handle, buffer, (size_t)n * sizeof(int16_t) * 2, &wrote, 1000);
        sent += (uint32_t)n;
    }
}

void setup() {
    Serial.begin(SERIAL_BAUD);
    delay(200);

    pixel.begin();
    pixel.setBrightness(LED_BRIGHTNESS);
    setPixelColor(255, 90, 0);

    Serial.println();
    Serial.println("========================================");
    Serial.println(" Vibration Hardware Test (MAX98357A)");
    Serial.println("========================================");
    Serial.printf("I2S pins: BCK=%d WS=%d DO=%d\n",
                  (int)I2S_BCK_IO, (int)I2S_WS_IO, (int)I2S_DO_IO);

    if (!setupI2S()) {
        setPixelColor(255, 0, 0);
        Serial.println("I2S setup FAILED");
        while (true) {
            delay(1000);
        }
    }
    Serial.println("I2S ready. Starting tone sequence...");
}

void loop() {
    static const float kFreqs[] = {60.0f, 100.0f, 160.0f, 220.0f, 350.0f, 500.0f};
    static const size_t kFreqCount = sizeof(kFreqs) / sizeof(kFreqs[0]);
    static size_t index = 0;

    float freq = kFreqs[index];
    index = (index + 1) % kFreqCount;

    Serial.printf("PLAY %.0f Hz\n", freq);
    setPixelColor(30, 144, 255);
    playTone(freq, TEST_TONE_MS);

    Serial.println("PAUSE");
    setPixelColor(0, 180, 90);
    delay(TEST_PAUSE_MS);
}
