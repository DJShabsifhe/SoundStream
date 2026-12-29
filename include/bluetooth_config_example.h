// Copy this file to include/bluetooth_config.h to customize the Bluetooth firmware.

// Bluetooth device name shown to phones / computers
#define BT_DEVICE_NAME "Embracing Pulse"

// MAX98357A I2S pins (same as the Wi-Fi firmware V1 hardware)
#define BT_I2S_BCK_IO 4
#define BT_I2S_WS_IO 5
#define BT_I2S_DO_IO 9

// Audio output format
#define BT_SAMPLE_RATE 44100
#define BT_BITS_PER_SAMPLE 16
#define BT_CHANNELS 2
#define BT_DMA_BUFFER_SIZE 512
#define BT_DMA_BUFFER_COUNT 8

// Serial monitor baud rate
#define BT_SERIAL_BAUD 115200
