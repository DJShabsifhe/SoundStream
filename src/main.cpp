#include <WiFi.h>
#include <WiFiUdp.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <driver/i2s_std.h>
#include <Arduino.h>
#include <Adafruit_NeoPixel.h>
#include <ArduinoOTA.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <freertos/semphr.h>

// Which you should have in your /include folder
#include "receiver_config.h"

// Fallback defaults for compatibility with older receiver_config.h files
#ifndef WIFI_RECONNECT_INTERVAL_MS
#define WIFI_RECONNECT_INTERVAL_MS 500
#endif
#ifndef WIFI_RECONNECT_MAX_MS
#define WIFI_RECONNECT_MAX_MS 6000
#endif
#ifndef I2S_WRITE_TIMEOUT_MS
#define I2S_WRITE_TIMEOUT_MS 50
#endif

// 3-amplifier (dual I2S) hardware defaults
#ifndef I2S1_NUM
#define I2S1_NUM 1
#endif
#ifndef I2S1_BCK_IO
#define I2S1_BCK_IO GPIO_NUM_6
#endif
#ifndef I2S1_WS_IO
#define I2S1_WS_IO GPIO_NUM_7
#endif
#ifndef I2S1_DO_IO
#define I2S1_DO_IO GPIO_NUM_8
#endif
#ifndef CROSSOVER_FREQ_HZ
#define CROSSOVER_FREQ_HZ 220
#endif
#ifndef CONTROL_PORT
#define CONTROL_PORT 6669
#endif

// Circular buffer structure
struct AudioBuffer {
    char data[BUFFER_SIZE];
    int length;
    bool filled;
};

enum AddBufferResult {
    ADD_OK = 0,
    ADD_BUFFER_FULL,
    ADD_INVALID_AUDIO
};

// Circular buffer management
AudioBuffer audioBuffers[NUM_BUFFERS];
volatile int writeIndex = 0;
volatile int readIndex = 0;
volatile int buffersAvailable = 0;
static SemaphoreHandle_t audioMutex = NULL;
static SemaphoreHandle_t ledMutex = NULL;

Adafruit_NeoPixel strip = Adafruit_NeoPixel(NUM_PIXELS, NEOPIXEL_PIN, NEO_GRB + NEO_KHZ800);

static unsigned int data_received_times = 0;
static unsigned long last_audio_packet_ms = 0;
WiFiUDP udp;
WiFiUDP discovery_udp;
#ifdef DIAG_NET
WiFiUDP diag_udp;
#endif
static i2s_chan_handle_t i2s_tx_handle = NULL;
#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "0.3"
#endif

#ifdef VEST_DUAL_I2S
static i2s_chan_handle_t i2s_tx_handle1 = NULL;
WiFiUDP control_udp;
static bool firmware_crossover_enabled = true;
static float firmware_crossover_freq = (float)CROSSOVER_FREQ_HZ;
static float firmware_chest_gain = 1.0f;
static float firmware_shoulder_gain = 1.0f;
// Per-channel 2nd-order complementary crossover state (L/R shoulders)
static float lp_l1 = 0.0f, lp_l2 = 0.0f;
static float lp_r1 = 0.0f, lp_r2 = 0.0f;
static int16_t chest_buf[BUFFER_SIZE / 2];
static int16_t shoulder_buf[BUFFER_SIZE / 2];
#define FIRMWARE_VARIANT "3AMP"
#define FIRMWARE_CAPS "CROSSOVER"
#define ACK_PAYLOAD "OK|3AMP|CROSSOVER|" FIRMWARE_VERSION
#else
#define FIRMWARE_VARIANT "CLASSIC"
#define FIRMWARE_CAPS ""
#define ACK_PAYLOAD "OK|CLASSIC||" FIRMWARE_VERSION
#endif

#ifdef DIAG_LOG
static unsigned long diag_rx = 0;
static unsigned long diag_ack = 0;
static unsigned long diag_ackfail = 0;
static unsigned long diag_full = 0;
static unsigned long diag_invalid = 0;
static unsigned long diag_toolarge = 0;
static unsigned long diag_badread = 0;
static unsigned long diag_i2s_err = 0;
static unsigned long diag_loops = 0;
static unsigned long diag_rebind = 0;
static unsigned long diag_gaps = 0;
static unsigned long diag_max_gap_ms = 0;
static unsigned long diag_underruns = 0;
static unsigned int diag_min_avail = 0xFFFFFFFFu;
static unsigned int diag_max_avail = 0;
static unsigned long diag_last_rx_ms = 0;
static bool diag_have_rx = false;
static bool diag_underrun_latched = false;
#endif

void setup_i2s();
String get_device_name_with_mac();
static void audioPlaybackTask(void* arg);
void broadcast_device_info();
void handle_discovery_request();
void set_led_color(uint8_t r, uint8_t g, uint8_t b);
unsigned long compute_playback_interval_ms(int num_bytes);

bool wifi_connected = false;
static unsigned long reconnect_started_at = 0;
static unsigned long last_reconnect_attempt = 0;

void set_led_color(uint8_t r, uint8_t g, uint8_t b) {
    static bool initialized = false;
    static uint8_t last_r = 0, last_g = 0, last_b = 0;
    if (ledMutex) xSemaphoreTake(ledMutex, portMAX_DELAY);
    if (!initialized || last_r != r || last_g != g || last_b != b) {
        initialized = true;
        last_r = r;
        last_g = g;
        last_b = b;
        strip.setPixelColor(0, strip.Color(r, g, b));
        strip.show();
    }
    if (ledMutex) xSemaphoreGive(ledMutex);
}

unsigned long compute_playback_interval_ms(int num_bytes) {
    unsigned long bytes_per_frame = 2UL * (SAMPLE_BITS / 8UL); // Stereo PCM
    unsigned long bytes_per_sec = (unsigned long)SAMPLE_RATE * bytes_per_frame;
    if (bytes_per_sec == 0) {
        return 16;
    }
    unsigned long interval = (1000UL * (unsigned long)num_bytes) / bytes_per_sec;
    return (interval < 1) ? 1 : interval;
}

// ==================== WI-FI PROVISIONING (NVS + CAPTIVE PORTAL) ====================

static const char* WIFI_PREF_NS = "soundstream";
static const char* WIFI_KEY_SSID = "wifi_ssid";
static const char* WIFI_KEY_PASS = "wifi_pass";

static Preferences prefs;
static WebServer portalServer(80);
static DNSServer portalDns;
static String portalSsid;
static String portalOptions;
static unsigned long portalRestartAt = 0;

static String htmlEscape(const String& input) {
    String out = input;
    out.replace("&", "&amp;");
    out.replace("<", "&lt;");
    out.replace(">", "&gt;");
    out.replace("\"", "&quot;");
    out.replace("'", "&#39;");
    return out;
}

static void loadWifiCredentials(String& outSsid, String& outPass, bool& fromNvs) {
    prefs.begin(WIFI_PREF_NS, true);
    outSsid = prefs.getString(WIFI_KEY_SSID, "");
    outPass = prefs.getString(WIFI_KEY_PASS, "");
    prefs.end();
    fromNvs = outSsid.length() > 0;

    // First boot / migration: seed from compile-time receiver_config.h if valid
    if (!fromNvs && ssid && strlen(ssid) > 0 && strcmp(ssid, "somewifi") != 0) {
        outSsid = ssid;
        outPass = password ? password : "";
    }
}

static void saveWifiCredentials(const String& targetSsid, const String& targetPass) {
    prefs.begin(WIFI_PREF_NS, false);
    prefs.putString(WIFI_KEY_SSID, targetSsid);
    prefs.putString(WIFI_KEY_PASS, targetPass);
    prefs.end();
}

static bool connectWifi(const String& targetSsid, const String& targetPass) {
    if (targetSsid.length() == 0) {
        return false;
    }
    Serial.printf("Connecting to WiFi '%s'...\n", targetSsid.c_str());
    WiFi.disconnect(true);
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);  // Disable modem sleep for low-latency UDP audio
    WiFi.setAutoReconnect(true);
    delay(100);
    WiFi.begin(targetSsid.c_str(), targetPass.c_str());
    // Re-apply after STA start (STA_START event may restore modem sleep)
    WiFi.setSleep(false);

    int timeout_counter = 0;
    while (WiFi.status() != WL_CONNECTED && timeout_counter < WIFI_CONNECT_TIMEOUT) {
        delay(500);
        Serial.print(".");
        timeout_counter++;
    }
    Serial.println();
    if (WiFi.status() == WL_CONNECTED) {
        WiFi.setSleep(false);  // Ensure WIFI_PS_NONE is active on the connected STA
        return true;
    }
    return false;
}

static String buildPortalPage() {
    String page = R"HTML(<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>拾聪 EMBRACING · 背心配网</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f2f2ef;color:#111;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:460px;margin:0 auto;padding:28px 18px}
.brand{font-size:12px;letter-spacing:.14em;color:#6f6f68;margin-bottom:6px}
h1{font-size:22px;margin:0 0 8px}
p{font-size:13px;line-height:1.6;color:#55554f}
.card{background:#fff;border:1px solid #d4d4ce;padding:18px;margin-top:16px}
label{display:block;font-size:12px;font-weight:600;margin:12px 0 6px}
select,input{width:100%;height:40px;border:1px solid #b9b9b1;background:#fff;padding:0 10px;font-size:14px;border-radius:0;outline:none}
select:focus,input:focus{border-color:#111}
button{width:100%;height:42px;margin-top:18px;background:#111;color:#f2f2ef;border:0;font-size:14px;font-weight:700;cursor:pointer}
button:active{background:#e84a1b}
.tip{margin-top:12px;font-size:12px;color:#77776f}
</style></head>
<body><div class="wrap">
<div class="brand">拾聪 EMBRACING · STAGE BOX v0.2</div>
<h1>背心 Wi-Fi 配网</h1>
<p>选择或输入要连接的 2.4GHz Wi-Fi，保存后设备会自动重启并连接。以后更换路由器无需重新刷固件。</p>
<div class="card">
<form method="POST" action="/save">
<label for="net">附近的 2.4GHz Wi-Fi</label>
<select id="net" onchange="if(this.value){document.getElementById('ssid').value=this.value}">
<option value="">— 选择网络（也可手动输入）—</option>
)HTML";
    page += portalOptions;
    page += R"HTML(</select>
<label for="ssid">Wi-Fi 名称 (SSID)</label>
<input id="ssid" name="ssid" maxlength="64" autocomplete="off" autocapitalize="none" required>
<label for="pass">Wi-Fi 密码</label>
<input id="pass" name="pass" type="password" maxlength="64" autocomplete="off">
<button type="submit">保存并连接</button>
</form>
<div class="tip">仅支持 2.4GHz Wi-Fi。设备热点：)HTML";
    page += htmlEscape(portalSsid);
    page += R"HTML(</div>
</div></div></body></html>)HTML";
    return page;
}

static void handlePortalRoot() {
    portalServer.send(200, "text/html; charset=utf-8", buildPortalPage());
}

static void handlePortalSave() {
    String newSsid = portalServer.arg("ssid");
    newSsid.trim();
    String newPass = portalServer.arg("pass");
    if (newSsid.length() == 0) {
        portalServer.send(400, "text/html; charset=utf-8",
                          String("<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
                                 "<body style='font-family:sans-serif;padding:24px'><h3>Wi-Fi 名称不能为空</h3><a href='/'>返回</a></body>"));
        return;
    }
    saveWifiCredentials(newSsid, newPass);
    portalServer.send(200, "text/html; charset=utf-8",
                      String("<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
                             "<body style='font-family:sans-serif;padding:24px;background:#f2f2ef;color:#111'>"
                             "<h3>已保存，正在重启并连接 Wi-Fi…</h3>"
                             "<p>稍后回到原来的网络，即可在控制台看到这台背心。</p></body>"));
    // Let the HTTP response flush before rebooting (restart is handled in portal loop)
    portalServer.client().flush();
    portalRestartAt = millis() + 1500;
}

static void handlePortalNotFound() {
    portalServer.sendHeader("Location", String("http://") + WiFi.softAPIP().toString() + "/", true);
    portalServer.send(302, "text/plain", "");
}

static void startProvisioningPortal() {
    WiFi.disconnect(true);
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);

    // Scan once before starting AP so the list is ready on first page load
    int n = WiFi.scanNetworks();
    portalOptions = "";
    String seen = "\n";
    for (int i = 0; i < n; ++i) {
        String name = WiFi.SSID(i);
        if (name.length() == 0) continue;
        String key = "\n" + name + "\n";
        if (seen.indexOf(key) >= 0) continue;
        seen += name + "\n";
        String esc = htmlEscape(name);
        portalOptions += "<option value=\"" + esc + "\">" + esc + " (" + String((int)WiFi.RSSI(i)) + " dBm)</option>";
    }
    WiFi.scanDelete();

    WiFi.mode(WIFI_AP_STA);
    WiFi.setSleep(false);
    String mac = WiFi.macAddress();
    String suffix = mac.substring(mac.length() - 5);
    suffix.replace(":", "");
    portalSsid = "Vest-Setup-" + suffix;
    WiFi.softAP(portalSsid.c_str());

    portalDns.start(53, "*", WiFi.softAPIP());
    portalServer.on("/", HTTP_GET, handlePortalRoot);
    portalServer.on("/save", HTTP_POST, handlePortalSave);
    portalServer.onNotFound(handlePortalNotFound);
    portalServer.begin();

    Serial.printf("Wi-Fi setup portal started: SSID='%s', open http://%s/\n",
                  portalSsid.c_str(), WiFi.softAPIP().toString().c_str());
    set_led_color(255, 90, 0); // orange = provisioning / busy

    portalRestartAt = 0;
    while (true) {
        portalDns.processNextRequest();
        portalServer.handleClient();
        if (portalRestartAt != 0 && (long)(millis() - portalRestartAt) >= 0) {
            delay(50);
            ESP.restart();
        }
        delay(2);
    }
}

void setup() {
    Serial.begin(SERIAL_BAUD);
    audioMutex = xSemaphoreCreateMutex();
    ledMutex = xSemaphoreCreateMutex();

    strip.begin();
    strip.setBrightness(LED_BRIGHTNESS);
    set_led_color(LED_COLOR_INITIAL_R, LED_COLOR_INITIAL_G, LED_COLOR_INITIAL_B);

    String targetSsid;
    String targetPass;
    bool fromNvs = false;
    loadWifiCredentials(targetSsid, targetPass, fromNvs);

#ifdef FORCE_PORTAL_TEST
    startProvisioningPortal();
    return;
#endif

    if (!connectWifi(targetSsid, targetPass)) {
        Serial.println("WiFi connection failed; starting captive provisioning portal...");
        startProvisioningPortal();
        return;
    }

    if (!fromNvs || WiFi.SSID() != targetSsid) {
        saveWifiCredentials(targetSsid, targetPass);
    }
    Serial.print("Connected to WiFi! IP address: ");
    Serial.println(WiFi.localIP());
    Serial.printf("SSID: %s, Signal Strength (RSSI): %d dBm\n", WiFi.SSID().c_str(), (int)WiFi.RSSI());

    // Wireless OTA firmware updates (PlatformIO: -t upload --upload-port <device-ip>)
    {
        String otaHost = get_device_name_with_mac();
        ArduinoOTA.setHostname(otaHost.c_str());
        ArduinoOTA.onStart([]() {
            set_led_color(LED_COLOR_BUFFER_FULL_R, LED_COLOR_BUFFER_FULL_G, LED_COLOR_BUFFER_FULL_B);
        });
        ArduinoOTA.onEnd([]() {
            set_led_color(LED_COLOR_CONNECTED_R, LED_COLOR_CONNECTED_G, LED_COLOR_CONNECTED_B);
        });
        ArduinoOTA.begin();
        Serial.printf("OTA ready: %s\n", otaHost.c_str());
    }

    // Only initialize audio after WiFi is connected
    setup_i2s();

    // Initialize circular buffer and start decoupled playback task
    for (int i = 0; i < NUM_BUFFERS; i++) {
        audioBuffers[i].filled = false;
    }
    xTaskCreatePinnedToCore(audioPlaybackTask, "audio_play", 4096, NULL, 1, NULL, 1);

    set_led_color(LED_COLOR_CONNECTED_R, LED_COLOR_CONNECTED_G, LED_COLOR_CONNECTED_B); // Green = connected
    wifi_connected = true;

    // Start UDP for audio data
    int udp_begin_ok = udp.begin(PORT);
    last_audio_packet_ms = millis();
    Serial.printf("Listening on UDP port %d for audio data (begin=%d, ACK=%d, VALIDATE=%d)\n",
                  PORT, udp_begin_ok, (int)ACK_ENABLED, (int)VALIDATE_AUDIO_DATA);
    
    // Start UDP for device discovery
    if (DISCOVERY_ENABLED) {
        discovery_udp.begin(DISCOVERY_PORT);
        Serial.printf("Device discovery enabled on port %d\n", DISCOVERY_PORT);
        Serial.printf("Device name: %s\n", DEVICE_NAME);
        Serial.printf("Device MAC: %s\n", WiFi.macAddress().c_str());
    }

#ifdef DIAG_NET
    diag_udp.begin(6668);
#endif
#ifdef VEST_DUAL_I2S
    control_udp.begin(CONTROL_PORT);
    Serial.printf("Firmware crossover control enabled on UDP port %d\n", CONTROL_PORT);
#endif
}

static void setup_i2s_channel(int port, int bck, int ws, int dout,
                              i2s_chan_handle_t* out_handle, const char* label) {
    *out_handle = NULL;
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(port, I2S_ROLE_MASTER);
    chan_cfg.dma_desc_num = I2S_DMA_BUF_COUNT;
    chan_cfg.dma_frame_num = I2S_DMA_BUF_LEN;
    chan_cfg.auto_clear = I2S_TX_DESC_AUTO_CLEAR;

    esp_err_t err = i2s_new_channel(&chan_cfg, out_handle, NULL);
    if (err != ESP_OK) {
        Serial.printf("%s I2S channel alloc failed: %d\n", label, err);
        return;
    }

    i2s_std_config_t std_cfg = {};
    std_cfg.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE);
    std_cfg.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(
        (i2s_data_bit_width_t)SAMPLE_BITS, I2S_SLOT_MODE_STEREO);
    std_cfg.gpio_cfg.mclk = I2S_GPIO_UNUSED;
    std_cfg.gpio_cfg.bclk = (gpio_num_t)bck;
    std_cfg.gpio_cfg.ws = (gpio_num_t)ws;
    std_cfg.gpio_cfg.dout = (gpio_num_t)dout;
    std_cfg.gpio_cfg.din = I2S_GPIO_UNUSED;

    err = i2s_channel_init_std_mode(*out_handle, &std_cfg);
    if (err != ESP_OK) {
        Serial.printf("%s I2S init failed: %d\n", label, err);
        i2s_del_channel(*out_handle);
        *out_handle = NULL;
        return;
    }

    err = i2s_channel_enable(*out_handle);
    if (err != ESP_OK) {
        Serial.printf("%s I2S enable failed: %d\n", label, err);
        i2s_del_channel(*out_handle);
        *out_handle = NULL;
        return;
    }

    Serial.printf("%s I2S initialized: port=%d BCK=%d WS=%d DOUT=%d rate=%d bits=%d\n",
                  label, port, bck, ws, dout, SAMPLE_RATE, SAMPLE_BITS);
}

void setup_i2s() {
#ifdef VEST_DUAL_I2S
    // I2S0: chest amplifier (mono low-pass output sent on both slots)
    setup_i2s_channel((int)I2S_NUM, (int)I2S_BCK_IO, (int)I2S_WS_IO, (int)I2S_DO_IO,
                      &i2s_tx_handle, "Chest");
    // I2S1: two shoulder amplifiers sharing BCK/WS/DOUT; left/right slot selects amp
    setup_i2s_channel((int)I2S1_NUM, (int)I2S1_BCK_IO, (int)I2S1_WS_IO, (int)I2S1_DO_IO,
                      &i2s_tx_handle1, "Shoulder");
#else
    setup_i2s_channel((int)I2S_NUM, (int)I2S_BCK_IO, (int)I2S_WS_IO, (int)I2S_DO_IO,
                      &i2s_tx_handle, "Main");
#endif
}

AddBufferResult add_to_buffer(char* buffer, int len) {
    // Validate buffer length for stereo 16-bit samples
    if (len % 4 != 0) {
        Serial.printf("Warning: Invalid buffer length %d, truncating to %d\n", len, (len / 4) * 4);
        len = (len / 4) * 4;
    }

    if (len <= 0) {
        return ADD_INVALID_AUDIO;
    }

    // Validate sample values (optional; disabled by default so silent frames do not trigger warnings)
    if (VALIDATE_AUDIO_DATA) {
        int16_t* samples = (int16_t*)buffer;
        int num_samples = len / 2;
        bool valid_audio = false;
        
        for (int i = 0; i < num_samples && !valid_audio; i++) {
            int16_t sample = samples[i];
            // Check if sample is non-zero (above noise threshold)
            if (sample > MIN_AUDIO_AMPLITUDE || sample < -MIN_AUDIO_AMPLITUDE) {
                valid_audio = true;
            }
        }
        
        if (!valid_audio) {
            return ADD_INVALID_AUDIO;
        }
    }

    if (audioMutex) xSemaphoreTake(audioMutex, portMAX_DELAY);
    if (buffersAvailable >= NUM_BUFFERS) {
        if (audioMutex) xSemaphoreGive(audioMutex);
        return ADD_BUFFER_FULL;  // Buffer full
    }

    // Copy data to the next write buffer
    memcpy(audioBuffers[writeIndex].data, buffer, len);
    audioBuffers[writeIndex].length = len;
    audioBuffers[writeIndex].filled = true;
    
    writeIndex = (writeIndex + 1) % NUM_BUFFERS;
    buffersAvailable++;
    if (audioMutex) xSemaphoreGive(audioMutex);
    
    return ADD_OK;
}

void sound_play() {
    static bool is_playing = false;
    static unsigned long last_play_ms = 0;

    AudioBuffer current;
    bool hasData = false;
    if (audioMutex) xSemaphoreTake(audioMutex, portMAX_DELAY);
    if (buffersAvailable > 0 && audioBuffers[readIndex].filled) {
        current = audioBuffers[readIndex];
        audioBuffers[readIndex].filled = false;
        readIndex = (readIndex + 1) % NUM_BUFFERS;
        buffersAvailable--;
        hasData = true;
    }
    if (audioMutex) xSemaphoreGive(audioMutex);

    if (!hasData) {
        // Hold blue briefly across tiny gaps between network chunks so the
        // status LED does not flicker green at packet frequency.
        if (is_playing && (millis() - last_play_ms) > 350) {
            set_led_color(LED_COLOR_CONNECTED_R, LED_COLOR_CONNECTED_G, LED_COLOR_CONNECTED_B);
            is_playing = false;
        }
        return;  // No data to play
    }

    last_play_ms = millis();

    // Start/resume playing - always restore blue (also recovers from the
    // orange "buffer full" indication without waiting for the queue to empty).
    set_led_color(LED_COLOR_PLAYING_R, LED_COLOR_PLAYING_G, LED_COLOR_PLAYING_B);
    is_playing = true;

    AudioBuffer* currentBuffer = &current;

#ifdef VEST_DUAL_I2S
    if (i2s_tx_handle == NULL && i2s_tx_handle1 == NULL) {
        return;
    }

    const int frames = currentBuffer->length / 4; // 16-bit stereo frames
    const int16_t* in = (const int16_t*)currentBuffer->data;
    const float dt = 1.0f / (float)SAMPLE_RATE;
    float cutoff = firmware_crossover_freq;
    if (cutoff < 60.0f) cutoff = 60.0f;
    if (cutoff > (float)SAMPLE_RATE * 0.45f) cutoff = (float)SAMPLE_RATE * 0.45f;
    const float rc = 1.0f / (2.0f * 3.14159265f * cutoff);
    const float alpha = dt / (rc + dt);

    for (int i = 0; i < frames; i++) {
        const float l = (float)in[2 * i];
        const float r = (float)in[2 * i + 1];

        // 2nd-order cascaded low-pass per channel; high-pass = input - low-pass.
        // Filters keep running even when crossover is off so toggling is click-free.
        lp_l1 += alpha * (l - lp_l1);
        lp_l2 += alpha * (lp_l1 - lp_l2);
        lp_r1 += alpha * (r - lp_r1);
        lp_r2 += alpha * (lp_r1 - lp_r2);

        float chest_f;
        float shoulder_l;
        float shoulder_r;
        if (firmware_crossover_enabled) {
            chest_f = 0.5f * (lp_l2 + lp_r2); // chest: low band mono
            shoulder_l = l - lp_l2;           // left shoulder: high band L
            shoulder_r = r - lp_r2;           // right shoulder: high band R
        } else {
            chest_f = 0.5f * (l + r);         // full-band mono to chest
            shoulder_l = l;                   // full-band L to left shoulder
            shoulder_r = r;                   // full-band R to right shoulder
        }
        chest_f *= firmware_chest_gain;
        shoulder_l *= firmware_shoulder_gain;
        shoulder_r *= firmware_shoulder_gain;

        if (chest_f > 32767.0f) chest_f = 32767.0f;
        if (chest_f < -32768.0f) chest_f = -32768.0f;
        if (shoulder_l > 32767.0f) shoulder_l = 32767.0f;
        if (shoulder_l < -32768.0f) shoulder_l = -32768.0f;
        if (shoulder_r > 32767.0f) shoulder_r = 32767.0f;
        if (shoulder_r < -32768.0f) shoulder_r = -32768.0f;

        const int16_t chest_sample = (int16_t)chest_f;
        chest_buf[2 * i] = chest_sample;
        chest_buf[2 * i + 1] = chest_sample;
        shoulder_buf[2 * i] = (int16_t)shoulder_l;
        shoulder_buf[2 * i + 1] = (int16_t)shoulder_r;
    }

    if (frames > 0) {
        const size_t out_bytes = (size_t)frames * 4;
        if (i2s_tx_handle != NULL) {
            size_t wrote0 = 0;
            esp_err_t err0 = i2s_channel_write(i2s_tx_handle, chest_buf, out_bytes, &wrote0, I2S_WRITE_TIMEOUT_MS);
            if (err0 != ESP_OK || wrote0 != out_bytes) {
#ifdef DIAG_LOG
                diag_i2s_err++;
#endif
                Serial.printf("Warning: chest I2S write err=%d, wrote %u of %u bytes\n",
                              err0, (unsigned)wrote0, (unsigned)out_bytes);
            }
        }
        if (i2s_tx_handle1 != NULL) {
            size_t wrote1 = 0;
            esp_err_t err1 = i2s_channel_write(i2s_tx_handle1, shoulder_buf, out_bytes, &wrote1, I2S_WRITE_TIMEOUT_MS);
            if (err1 != ESP_OK || wrote1 != out_bytes) {
#ifdef DIAG_LOG
                diag_i2s_err++;
#endif
                Serial.printf("Warning: shoulder I2S write err=%d, wrote %u of %u bytes\n",
                              err1, (unsigned)wrote1, (unsigned)out_bytes);
            }
        }
    }
#else
    if (i2s_tx_handle == NULL) {
        return;
    }

    size_t wrote = 0;
    esp_err_t err = i2s_channel_write(
        i2s_tx_handle,
        currentBuffer->data,
        currentBuffer->length,
        &wrote,
        I2S_WRITE_TIMEOUT_MS
    );
    
    if (err != ESP_OK || wrote != (size_t)currentBuffer->length) {
#ifdef DIAG_LOG
        diag_i2s_err++;
#endif
        Serial.printf("Warning: I2S write err=%d, wrote %u of %d bytes\n", err, (unsigned)wrote, currentBuffer->length);
    }
#endif
}

// Dedicated playback task: blocking I2S writes live here so the network loop
// can always receive UDP packets and return ACKs immediately (low RTT, no
// audio stalls / dropped bursts while DMA is full).
static void audioPlaybackTask(void* arg) {
    (void)arg;
    for (;;) {
        bool hasData = false;
        if (audioMutex) xSemaphoreTake(audioMutex, portMAX_DELAY);
        hasData = (buffersAvailable > 0 && audioBuffers[readIndex].filled);
        if (audioMutex) xSemaphoreGive(audioMutex);

        if (hasData) {
            // i2s_channel_write blocks naturally at the real-time audio rate,
            // so no timer-based scheduling is needed. This avoids playback
            // drift accumulating into a ~70-100ms ring-buffer backlog.
            sound_play();
        } else {
            sound_play(); // switches LED back to green when queue empties
            vTaskDelay(pdMS_TO_TICKS(2));
        }
#ifdef DIAG_LOG
        {
            int av = buffersAvailable;
            if ((unsigned int)av < diag_min_avail) diag_min_avail = (unsigned int)av;
            if ((unsigned int)av > diag_max_avail) diag_max_avail = (unsigned int)av;
            if (hasData) {
                diag_underrun_latched = false;
            } else if (diag_have_rx && !diag_underrun_latched &&
                       (millis() - last_audio_packet_ms) < 300) {
                diag_underruns++;
                diag_underrun_latched = true;
            }
        }
#endif
    }
}

void play_continuous_tone() {
    if (!wifi_connected) return;  // Don't play if not connected
    
    static unsigned long last_tone_time = 0;
    static bool tone_state = false;
    unsigned long current_time = millis();

    if (current_time - last_tone_time >= (1000 / TONE_FREQUENCY) / 2) {
        last_tone_time = current_time;
        tone_state = !tone_state;

        char tone_buffer[BUFFER_SIZE];
        memset(tone_buffer, tone_state ? 0x7F : 0x80, sizeof(tone_buffer)); // Generate square wave
        sound_play();
    }
}

String get_device_name_with_mac() {
    // Get MAC address and extract last 4 hex characters
    String mac = WiFi.macAddress();
    // MAC format: XX:XX:XX:XX:XX:XX, extract last 4 hex chars (last 2 octets)
    int last_colon = mac.lastIndexOf(':');
    int second_last_colon = mac.lastIndexOf(':', last_colon - 1);
    String mac_suffix = mac.substring(second_last_colon + 1);
    mac_suffix.replace(":", "");
    
    // Combine DEVICE_NAME with MAC suffix: "SoundStream-AABB"
    String full_name = String(DEVICE_NAME);
    full_name += "-";
    full_name += mac_suffix;
    return full_name;
}

static void appendFirmwareInfo(String& message) {
    message += "|";
    message += FIRMWARE_VARIANT;
    message += "|";
    message += FIRMWARE_CAPS;
    message += "|";
    message += FIRMWARE_VERSION;
}

void broadcast_device_info() {
    if (!DISCOVERY_ENABLED || !wifi_connected) return;
    
    // Get unique device name (includes MAC address suffix)
    String device_name = get_device_name_with_mac();
    
    // Create discovery message: "SOUNDSTREAM_DISCOVERY|DEVICE_NAME|IP|PORT[|VARIANT|CAPS]"
    String message = "SOUNDSTREAM_DISCOVERY|";
    message += device_name;
    message += "|";
    message += WiFi.localIP().toString();
    message += "|";
    message += String(PORT);
    appendFirmwareInfo(message);
    
    // Broadcast to 255.255.255.255
    IPAddress broadcast = IPAddress(255, 255, 255, 255);
    discovery_udp.beginPacket(broadcast, DISCOVERY_PORT);
    discovery_udp.print(message);
    discovery_udp.endPacket();
}

void handle_discovery_request() {
    if (!DISCOVERY_ENABLED) return;
    
    int packetSize = discovery_udp.parsePacket();
    if (packetSize) {
        char buffer[256];
        int len = discovery_udp.read(buffer, sizeof(buffer) - 1);
        discovery_udp.clear();
        if (len > 0) {
            buffer[len] = '\0';
            String request = String(buffer);
            
            // Check if it's a discovery request: "SOUNDSTREAM_DISCOVERY_REQUEST"
            if (request.startsWith("SOUNDSTREAM_DISCOVERY_REQUEST")) {
                // Send response directly to requester
                IPAddress remoteIP = discovery_udp.remoteIP();
                int remotePort = discovery_udp.remotePort();
                
                // Get unique device name (includes MAC address suffix)
                String device_name = get_device_name_with_mac();
                
                // Create discovery response: "SOUNDSTREAM_DISCOVERY|DEVICE_NAME|IP|PORT[|VARIANT|CAPS]"
                String response = "SOUNDSTREAM_DISCOVERY|";
                response += device_name;
                response += "|";
                response += WiFi.localIP().toString();
                response += "|";
                response += String(PORT);
                appendFirmwareInfo(response);
                
                discovery_udp.beginPacket(remoteIP, remotePort);
                discovery_udp.print(response);
                discovery_udp.endPacket();
                
                Serial.printf("Sent discovery response to %s:%d\n", remoteIP.toString().c_str(), remotePort);
            }
        }
    }
}

void loop() {
    unsigned long current_time = millis();

    // Check WiFi connection status with non-blocking reconnect before restarting
    if (WiFi.status() != WL_CONNECTED) {
        if (wifi_connected) {
            wifi_connected = false;
            reconnect_started_at = current_time;
            last_reconnect_attempt = 0;
            set_led_color(LED_COLOR_NOT_CONNECTED_R, LED_COLOR_NOT_CONNECTED_G, LED_COLOR_NOT_CONNECTED_B); // Red = not connected
            Serial.println("WiFi disconnected! Attempting non-blocking reconnect...");
        }

        if (current_time - last_reconnect_attempt >= WIFI_RECONNECT_INTERVAL_MS) {
            last_reconnect_attempt = current_time;
            WiFi.reconnect();
            Serial.printf("Reconnecting to WiFi... (%lu/%d ms)\n",
                          current_time - reconnect_started_at, WIFI_RECONNECT_MAX_MS);
        }

        if (current_time - reconnect_started_at >= WIFI_RECONNECT_MAX_MS) {
            Serial.println("WiFi reconnect timed out! Restarting...");
            delay(WIFI_RECONNECT_DELAY);
            ESP.restart();
        }
        return;
    }

    // Transition back to connected after a transient drop
    if (!wifi_connected) {
        wifi_connected = true;
        reconnect_started_at = 0;
        last_reconnect_attempt = 0;
        WiFi.setSleep(false);
        set_led_color(LED_COLOR_CONNECTED_R, LED_COLOR_CONNECTED_G, LED_COLOR_CONNECTED_B);
        Serial.print("WiFi reconnected! IP address: ");
        Serial.println(WiFi.localIP());
    }

    ArduinoOTA.handle();

    // Handle device discovery
    if (DISCOVERY_ENABLED) {
        static unsigned long last_broadcast = 0;
        
        // Periodic broadcast
        if (current_time - last_broadcast >= DISCOVERY_BROADCAST_INTERVAL) {
            broadcast_device_info();
            last_broadcast = current_time;
        }
        
        // Handle discovery requests
        handle_discovery_request();
    }

#ifdef VEST_DUAL_I2S
    // Runtime crossover control from the PC web server (UDP CONTROL_PORT)
    int control_size = control_udp.parsePacket();
    if (control_size > 0) {
        char control_buf[64];
        int control_len = control_udp.read(control_buf, sizeof(control_buf) - 1);
        control_udp.clear();
        if (control_len > 0) {
            control_buf[control_len] = '\0';
            if (strncmp(control_buf, "CROSSOVER|", 10) == 0) {
                firmware_crossover_enabled = (control_buf[10] == '1');
                const char* p = strchr(control_buf + 10, '|');
                if (p != NULL) {
                    int freq = atoi(p + 1);
                    float max_freq = (float)SAMPLE_RATE * 0.45f;
                    if (freq < 60) freq = 60;
                    if ((float)freq > max_freq) freq = (int)max_freq;
                    firmware_crossover_freq = (float)freq;
                }
            } else if (strncmp(control_buf, "GAINS|", 6) == 0) {
                int cg = 100, sg = 100;
                if (sscanf(control_buf + 6, "%d|%d", &cg, &sg) == 2) {
                    if (cg < 0) cg = 0; if (cg > 300) cg = 300;
                    if (sg < 0) sg = 0; if (sg > 300) sg = 300;
                    firmware_chest_gain = cg / 100.0f;
                    firmware_shoulder_gain = sg / 100.0f;
                }
            }
        }
    }
#endif

    // Recover from a stale lwIP UDP socket (e.g. an ICMP port-unreachable
    // generated when the PC sender restarts on a new source port). If no
    // audio packet has arrived for 1.2 s, rebind the UDP socket cleanly.
    if (current_time - last_audio_packet_ms > 1200) {
#ifdef DIAG_LOG
        diag_rebind++;
#endif
        udp.stop();
        udp.begin(PORT);
        last_audio_packet_ms = current_time;
    }

    char buffer[BUFFER_SIZE];

    // Handle incoming data (drain up to a few packets per loop without starving playback).
    // Only call parsePacket() at the top of the loop. Calling it once more after the
    // 4-packet limit can prefetch a datagram into NetworkUDP's internal rx_buffer and
    // then return 0 on subsequent calls, stalling audio until the 1.2s socket rebind.
    for (int drained = 0; drained < 4; ++drained) {
        int packetSize = udp.parsePacket();
        if (packetSize <= 0) {
            break;
        }
        unsigned long rx_ms = millis();
#ifdef DIAG_LOG
        if (diag_have_rx) {
            unsigned long gap_ms = rx_ms - diag_last_rx_ms;
            if (gap_ms > 30) {
                diag_gaps++;
                if (gap_ms > diag_max_gap_ms) diag_max_gap_ms = gap_ms;
            }
        }
        diag_have_rx = true;
        diag_last_rx_ms = rx_ms;
#endif
        last_audio_packet_ms = rx_ms;
        if (packetSize > BUFFER_SIZE) {
#ifdef DIAG_LOG
            diag_toolarge++;
#endif
            Serial.printf("Warning: Packet too large (%d > %d), discarding\n", packetSize, BUFFER_SIZE);
            udp.flush();
        } else {
            int len = udp.read(buffer, BUFFER_SIZE);
            if (len > 0 && len == packetSize) {
#ifdef DIAG_LOG
                diag_rx++;
#endif
                AddBufferResult res = add_to_buffer(buffer, len);
                if (res == ADD_OK) {
                    data_received_times++;
                    if (ACK_ENABLED) {
                        // ACK must go out from the same bound socket/port (6666);
                        // a separate ephemeral sender port gets filtered by the
                        // Windows host firewall on the PC sender side.
                        char ack_buf[72];
                        snprintf(ack_buf, sizeof(ack_buf), "%s|%d|%d",
                                 ACK_PAYLOAD, (int)WiFi.RSSI(), (int)buffersAvailable);
                        udp.beginPacket(udp.remoteIP(), udp.remotePort());
                        udp.write((const uint8_t *)ack_buf, strlen(ack_buf));
#ifdef DIAG_LOG
                        int ack_result = udp.endPacket();
                        if (ack_result) diag_ack++; else diag_ackfail++;
#else
                        udp.endPacket();
#endif
                    }
                } else if (res == ADD_BUFFER_FULL) {
#ifdef DIAG_LOG
                    diag_full++;
#else
                    Serial.println("Buffer full, dropping packet");
#endif
                    set_led_color(LED_COLOR_BUFFER_FULL_R, LED_COLOR_BUFFER_FULL_G, LED_COLOR_BUFFER_FULL_B); // Orange = buffer full
                } else {
#ifdef DIAG_LOG
                    diag_invalid++;
#endif
                }
                // ADD_INVALID_AUDIO (e.g. silence when VALIDATE_AUDIO_DATA=true) is ignored without false buffer-full alert
            } else {
#ifdef DIAG_LOG
                diag_badread++;
#endif
            }
        }
    }

    // Reset counter periodically
    static unsigned long last_check = 0;
    if (current_time - last_check > BUFFER_CHECK_INTERVAL_MS) {
        last_check = current_time;
        data_received_times = 0;
    }

#ifdef DIAG_NET
    int diag_sz = diag_udp.parsePacket();
    if (diag_sz > 0) {
        char diag_in[32];
        diag_udp.read(diag_in, sizeof(diag_in) - 1);
        char diag_out[224];
        int diag_len = snprintf(
            diag_out, sizeof(diag_out),
            "DIAG rx=%lu ack=%lu ackfail=%lu full=%lu invalid=%lu toolarge=%lu badread=%lu i2s_err=%lu heap=%lu avail=%d uavail=%d loops=%lu rssi=%d",
            diag_rx, diag_ack, diag_ackfail, diag_full, diag_invalid, diag_toolarge,
            diag_badread, diag_i2s_err, (unsigned long)ESP.getFreeHeap(), (int)buffersAvailable,
            udp.available(), diag_loops, (int)WiFi.RSSI());
        diag_udp.beginPacket(diag_udp.remoteIP(), diag_udp.remotePort());
        diag_udp.write((const uint8_t *)diag_out, (size_t)diag_len);
        diag_udp.endPacket();
    }
    diag_loops++;
#endif
#ifdef DIAG_LOG
#ifndef DIAG_SILENT
    static unsigned long last_diag = 0;
    if (current_time - last_diag >= 2000) {
        last_diag = current_time;
        Serial.printf("[DIAG] avail=%d minav=%u maxav=%u under=%lu gaps=%lu maxgap=%lu rebind=%lu rx=%lu ack=%lu ackfail=%lu full=%lu invalid=%lu toolarge=%lu badread=%lu i2s_err=%lu heap=%lu rssi=%d\n",
                      (int)buffersAvailable, diag_min_avail, diag_max_avail, diag_underruns,
                      diag_gaps, diag_max_gap_ms, diag_rebind,
                      diag_rx, diag_ack, diag_ackfail, diag_full,
                      diag_invalid, diag_toolarge, diag_badread, diag_i2s_err,
                      (unsigned long)ESP.getFreeHeap(), (int)WiFi.RSSI());
        diag_rx = diag_ack = diag_ackfail = diag_full = diag_invalid = diag_toolarge = diag_badread = diag_i2s_err = 0;
        diag_rebind = diag_gaps = diag_max_gap_ms = diag_underruns = 0;
        diag_min_avail = 0xFFFFFFFFu;
        diag_max_avail = 0;
        diag_loops = 0;
    }
#endif
#endif
}