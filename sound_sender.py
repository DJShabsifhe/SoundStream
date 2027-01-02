#! env python3

import socket
import select
import datetime
import threading
import copy
import ipaddress
import math
from queue import Queue, Full, Empty
import time
from collections import deque
import sys
import json
import os

try:
    import curses
except ImportError:
    curses = None

try:
    import pyaudio
except ImportError:
    pyaudio = None

try:
    import numpy as np
except ImportError:
    np = None

try:
    import soundcard as sc
except ImportError:
    sc = None

LOOPBACK_INDEX_BASE = 10000
SOUNDCARD_MIC_INDEX_BASE = 20000

# Configuration file path (desktop app sets SOUNDSTREAM_DATA_DIR to per-user data dir)
_data_dir = os.environ.get('SOUNDSTREAM_DATA_DIR', '').strip()
if _data_dir:
    os.makedirs(_data_dir, exist_ok=True)
    CONFIG_FILE = os.path.join(_data_dir, 'sender_config.json')
else:
    CONFIG_FILE = 'sender_config.json'

# Initialize logging
log_messages = deque(maxlen=1000)  # Store last 1000 messages
log_lock = threading.Lock()

# Maximum software gain applied by the PC sender
MAX_VOLUME_FACTOR = 8.0

# Default configuration
DEFAULT_CONFIG = {
    "audio": {
        "format": "paInt16",
        "channels": 1,
        "rate": 8000,
        "chunk": 256,
        "packet_bytes": 512,
        "volume_factor": 2.0,
        "muted": False,
        "voice_boost": True,
        "low_latency": False,
        "chest_gain": 1.0,
        "shoulder_gain": 1.0,
        "crossover_enabled": False,
        "crossover_freq": 220,
        "audio_source": "blackhole",
        "last_audio_device_name": "",
        "exception_on_overflow": False
    },
    "network": {
        "socket_timeout": 0.05,
        "ack_timeout": 0.05,
        "queue_maxsize": 64
    },
    "devices": [],
    "logging": {
        "max_messages": 1000,
        "log_to_file": False,
        "log_file_path": "soundstream.log"
    },
    "ui": {
        "refresh_rate": 30,
        "enable_colors": True,
        "setup_completed": False
    }
}

def deep_merge_config(base, override):
    """Recursively merge override dict into a deep copy of base."""
    merged = copy.deepcopy(base)
    if not isinstance(override, dict):
        return merged
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_config(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged

def sanitize_config(cfg):
    """Clamp and normalize critical configuration values."""
    audio_cfg = cfg.setdefault('audio', {})
    audio_cfg['rate'] = max(4000, int(audio_cfg.get('rate', 8000)))
    audio_cfg['chunk'] = max(32, int(audio_cfg.get('chunk', 256)))

    packet_bytes = max(64, int(audio_cfg.get('packet_bytes', 512)))
    # Align to 4-byte stereo 16-bit frame boundary
    packet_bytes = (packet_bytes // 4) * 4
    audio_cfg['packet_bytes'] = max(4, packet_bytes)

    volume = float(audio_cfg.get('volume_factor', 2.0))
    audio_cfg['volume_factor'] = max(0.0, min(MAX_VOLUME_FACTOR, volume))
    audio_cfg['muted'] = bool(audio_cfg.get('muted', False))
    audio_cfg['voice_boost'] = bool(audio_cfg.get('voice_boost', True))
    audio_cfg['low_latency'] = bool(audio_cfg.get('low_latency', False))
    audio_cfg['chest_gain'] = max(0.0, min(3.0, float(audio_cfg.get('chest_gain', 1.0))))
    audio_cfg['shoulder_gain'] = max(0.0, min(3.0, float(audio_cfg.get('shoulder_gain', 1.0))))
    audio_cfg['crossover_enabled'] = bool(audio_cfg.get('crossover_enabled', False))
    crossover_freq = int(audio_cfg.get('crossover_freq', 220))
    max_freq = max(100, audio_cfg['rate'] // 2 - 100)
    audio_cfg['crossover_freq'] = max(60, min(max_freq, crossover_freq))
    audio_cfg['last_audio_device_name'] = str(audio_cfg.get('last_audio_device_name', ''))

    net_cfg = cfg.setdefault('network', {})
    net_cfg['socket_timeout'] = max(0.0, float(net_cfg.get('socket_timeout', 0.05)))
    net_cfg['ack_timeout'] = max(0.0, float(net_cfg.get('ack_timeout', 0.05)))
    net_cfg['queue_maxsize'] = max(1, min(256, int(net_cfg.get('queue_maxsize', 64))))

    if not isinstance(cfg.get('devices'), list):
        cfg['devices'] = []
    return cfg

def validate_device(device):
    """Validate a device entry dict. Returns (clean_device, error_message)."""
    if not isinstance(device, dict):
        return None, "Device payload must be an object"
    name = str(device.get('name', '')).strip()
    ip_str = str(device.get('ip', '')).strip()
    if not name:
        return None, "Device name cannot be empty"
    try:
        ipaddress.IPv4Address(ip_str)
    except ValueError:
        return None, f"Invalid IPv4 address: {ip_str}"
    try:
        port = int(device.get('port'))
    except (TypeError, ValueError):
        return None, "Port must be an integer"
    if not 1 <= port <= 65535:
        return None, "Port must be between 1 and 65535"
    clean = {'name': name, 'ip': ip_str, 'port': port}
    try:
        clean['volume'] = max(0.0, min(4.0, float(device.get('volume', 1.0))))
    except (TypeError, ValueError):
        clean['volume'] = 1.0
    firmware = str(device.get('firmware', '')).strip().lower()
    if firmware:
        clean['firmware'] = firmware
    firmware_version = str(device.get('firmware_version', '')).strip()
    if firmware_version:
        clean['firmware_version'] = firmware_version
    if 'capabilities' in device:
        raw_caps = device.get('capabilities')
        if isinstance(raw_caps, str):
            raw_caps = raw_caps.split(',')
        if isinstance(raw_caps, (list, tuple)):
            clean['capabilities'] = [str(c).strip().lower() for c in raw_caps if str(c).strip()]
    if 'crossover_supported' in device:
        clean['crossover_supported'] = bool(device.get('crossover_supported'))
    elif 'capabilities' in clean:
        clean['crossover_supported'] = 'crossover' in clean['capabilities']
    return clean, None

def load_config():
    """Load configuration from JSON file with deep merge and validation."""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
            return sanitize_config(deep_merge_config(DEFAULT_CONFIG, loaded))
        except Exception as e:
            print(f"Error loading config file: {e}")
            print("Using default configuration")
            return sanitize_config(copy.deepcopy(DEFAULT_CONFIG))
    else:
        default_cfg = sanitize_config(copy.deepcopy(DEFAULT_CONFIG))
        save_config(default_cfg)
        return default_cfg

def save_config(cfg):
    """Atomically save configuration to JSON file."""
    tmp_file = f"{CONFIG_FILE}.tmp"
    try:
        with open(tmp_file, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, CONFIG_FILE)
        return True
    except Exception as e:
        print(f"Error saving config file: {e}")
        try:
            if os.path.exists(tmp_file):
                os.remove(tmp_file)
        except OSError:
            pass
        return False

# Load configuration
config = load_config()

# Extract configuration values
DEVICES = config['devices']
FORMAT = getattr(pyaudio, config['audio']['format'], pyaudio.paInt16) if pyaudio else None
CHANNELS = config['audio']['channels']
RATE = config['audio']['rate']
CHUNK = config['audio']['chunk']
PACKET_BYTES = config['audio']['packet_bytes']
VOLUME_FACTOR = config['audio']['volume_factor']
MUTED = config['audio']['muted']
VOICE_BOOST_ENABLED = config['audio']['voice_boost']
LOW_LATENCY_MODE = config['audio']['low_latency']
CHEST_GAIN = config['audio']['chest_gain']
SHOULDER_GAIN = config['audio']['shoulder_gain']
CROSSOVER_ENABLED = config['audio']['crossover_enabled']
CROSSOVER_FREQ = config['audio']['crossover_freq']
AUDIO_SOURCE = config['audio']['audio_source']
LAST_AUDIO_DEVICE_NAME = config['audio']['last_audio_device_name']
EXCEPTION_ON_OVERFLOW = config['audio']['exception_on_overflow']

SOCKET_TIMEOUT = config['network']['socket_timeout']
ACK_TIMEOUT = config['network']['ack_timeout']
QUEUE_MAXSIZE = config['network']['queue_maxsize']

LOG_MAX_MESSAGES = config['logging']['max_messages']
LOG_TO_FILE = config['logging']['log_to_file']
LOG_FILE_PATH = config['logging']['log_file_path']

UI_REFRESH_RATE = config['ui']['refresh_rate']
UI_ENABLE_COLORS = config['ui']['enable_colors']

def sync_globals_from_config():
    """Refresh module-level globals after config changes."""
    global DEVICES, FORMAT, CHANNELS, RATE, CHUNK, PACKET_BYTES
    global VOLUME_FACTOR, MUTED, VOICE_BOOST_ENABLED, LOW_LATENCY_MODE, CHEST_GAIN, SHOULDER_GAIN, CROSSOVER_ENABLED, CROSSOVER_FREQ
    global AUDIO_SOURCE, LAST_AUDIO_DEVICE_NAME, EXCEPTION_ON_OVERFLOW
    global SOCKET_TIMEOUT, ACK_TIMEOUT, QUEUE_MAXSIZE
    global LOG_MAX_MESSAGES, LOG_TO_FILE, LOG_FILE_PATH
    global UI_REFRESH_RATE, UI_ENABLE_COLORS

    sanitize_config(config)
    DEVICES = config['devices']
    if pyaudio:
        FORMAT = getattr(pyaudio, config['audio']['format'], pyaudio.paInt16)
    CHANNELS = config['audio']['channels']
    RATE = config['audio']['rate']
    CHUNK = config['audio']['chunk']
    PACKET_BYTES = config['audio']['packet_bytes']
    VOLUME_FACTOR = config['audio']['volume_factor']
    MUTED = config['audio']['muted']
    VOICE_BOOST_ENABLED = config['audio']['voice_boost']
    LOW_LATENCY_MODE = config['audio']['low_latency']
    CHEST_GAIN = config['audio']['chest_gain']
    SHOULDER_GAIN = config['audio']['shoulder_gain']
    CROSSOVER_ENABLED = config['audio']['crossover_enabled']
    CROSSOVER_FREQ = config['audio']['crossover_freq']
    AUDIO_SOURCE = config['audio']['audio_source']
    LAST_AUDIO_DEVICE_NAME = config['audio']['last_audio_device_name']
    EXCEPTION_ON_OVERFLOW = config['audio']['exception_on_overflow']

    SOCKET_TIMEOUT = config['network']['socket_timeout']
    ACK_TIMEOUT = config['network']['ack_timeout']
    QUEUE_MAXSIZE = config['network']['queue_maxsize']

    LOG_MAX_MESSAGES = config['logging']['max_messages']
    LOG_TO_FILE = config['logging']['log_to_file']
    LOG_FILE_PATH = config['logging']['log_file_path']

    UI_REFRESH_RATE = config['ui']['refresh_rate']
    UI_ENABLE_COLORS = config['ui']['enable_colors']

# Update log messages deque with configured max size
log_messages = deque(maxlen=LOG_MAX_MESSAGES)

# Global variables for device management
device_queues = {}
device_sockets = {}
device_threads = {}
device_stats = {}
stats_lock = threading.Lock()
stop_threads = False

# Device Discovery Configuration
DISCOVERY_PORT = 6667
CONTROL_PORT = 6669      # Firmware feature control (crossover on/off)
DISCOVERY_TIMEOUT = 2.5  # Single-socket discovery window in seconds


def send_device_crossover_control(device, enabled):
    """Send runtime crossover enable/frequency and zone gains to a V2 device."""
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        payload = f"CROSSOVER|{1 if enabled else 0}|{int(round(CROSSOVER_FREQ))}".encode()
        gains = f"GAINS|{int(round(CHEST_GAIN * 100))}|{int(round(SHOULDER_GAIN * 100))}".encode()
        sock.sendto(payload, (device['ip'], CONTROL_PORT))
        sock.sendto(gains, (device['ip'], CONTROL_PORT))
    except OSError:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

def _new_device_stat(name):
    return {
        'name': name,
        'status': 'waiting',
        'packets_sent': 0,
        'packets_acked': 0,
        'packets_dropped': 0,
        'consecutive_timeouts': 0,
        'last_ack_time': None,
        'last_rtt_ms': None,
        'avg_rtt_ms': None,
        'last_error': None,
        'last_error_time': 0.0,
        'last_drop_time': 0.0,
        'rssi_dbm': None,
        'buffer_level': None,
        # Rolling 5-second link quality window
        'window_start': time.time(),
        'window_sent': 0,
        'window_acked': 0,
        'window_loss_pct': 0.0,
        # Firmware identity / capabilities learned from ACK payload
        'firmware': None,
        'firmware_version': '',
        'capabilities': [],
        'crossover_supported': False,
    }

def reset_device_stats(devices=None):
    """Initialize structured stats for configured devices."""
    target_devices = DEVICES if devices is None else devices
    with stats_lock:
        device_stats.clear()
        for dev in target_devices:
            device_stats[dev['name']] = _new_device_stat(dev['name'])

def get_device_stats(is_streaming=True):
    """Return a JSON-serializable snapshot of per-device link metrics."""
    now = time.time()
    snapshot = {}
    with stats_lock:
        for dev in DEVICES:
            name = dev['name']
            st = device_stats.get(name)
            if st is None:
                st = _new_device_stat(name)
            q = device_queues.get(name)
            queue_size = q.qsize() if q is not None else 0

            status = st['status']
            last_ack_age_ms = None
            if st['last_ack_time'] is not None:
                last_ack_age_ms = round((now - st['last_ack_time']) * 1000.0, 1)

            if not is_streaming:
                status = 'ready'
            elif st['status'] == 'error' and st.get('last_error') and (now - st.get('last_error_time', 0.0)) < 2.0:
                status = 'error'
            elif st['last_ack_time'] is not None and (now - st['last_ack_time']) > 3.0:
                status = 'timeout'
            elif st['consecutive_timeouts'] >= 3 and (st['last_ack_time'] is None or (now - st['last_ack_time']) > 1.5):
                status = 'timeout'
            elif now - st['last_drop_time'] < 1.5 and st['packets_dropped'] > 0:
                status = 'buffer_full'
            elif st['packets_sent'] == 0:
                status = 'waiting'
            elif st['last_ack_time'] is None:
                status = 'waiting'
            else:
                status = 'connected'

            if status != 'connected':
                st['avg_rtt_ms'] = None
            st['status'] = status

            # Rolling 5-second loss: one dropped packet no longer shows up as
            # >1% loss in a tiny 1-second window, while sustained loss still shows.
            if now - st.get('window_start', now) >= 5.0:
                win_sent = st.get('window_sent', 0)
                win_acked = st.get('window_acked', 0)
                if win_sent >= 10:
                    win_loss = ((win_sent - win_acked) / win_sent) * 100.0
                    st['window_loss_pct'] = round(max(0.0, min(100.0, win_loss)), 1)
                else:
                    st['window_loss_pct'] = 0.0
                st['window_sent'] = 0
                st['window_acked'] = 0
                st['window_start'] = now

            sent = st['packets_sent']
            acked = st['packets_acked']
            loss_pct = st.get('window_loss_pct', 0.0)

            snapshot[name] = {
                'name': name,
                'status': status,
                'packets_sent': sent,
                'packets_acked': acked,
                'packets_dropped': st['packets_dropped'],
                'loss_pct': max(0.0, min(100.0, loss_pct)),
                'last_rtt_ms': round(st['last_rtt_ms'], 1) if st['last_rtt_ms'] is not None else None,
                'avg_rtt_ms': round(st['avg_rtt_ms'], 1) if st['avg_rtt_ms'] is not None else None,
                'last_ack_age_ms': last_ack_age_ms,
                'queue_size': queue_size,
                'last_error': st['last_error'],
                'rssi_dbm': st.get('rssi_dbm'),
                'buffer_level': st.get('buffer_level'),
                'firmware': st.get('firmware'),
                'firmware_version': st.get('firmware_version') or '',
                'capabilities': list(st.get('capabilities') or []),
                'crossover_supported': bool(st.get('crossover_supported', False)),
            }
    return snapshot

class CrossoverState:
    """Persistent state for 2nd-order complementary RC crossover (L=low, R=high)."""
    def __init__(self):
        self.lp1 = 0.0
        self.lp2 = 0.0

    def reset(self):
        self.lp1 = 0.0
        self.lp2 = 0.0


class VoiceBoostState:
    """Stateful peaking-EQ voice enhancer (broad speech-band emphasis).

    Two RBJ peaking biquads emphasize ~300-3400 Hz (speech formants) relative
    to bass/treble so voices drive the vest noticeably harder without needing
    unbounded broadband gain.
    """

    BANDS = (
        (1150.0, 0.55, 12.0),  # warm body / speech fundamentals
        (2800.0, 0.90, 5.0),   # presence / consonant clarity
    )

    def __init__(self):
        self._rate = None
        self._bands = []
        self.reset()

    def reset(self):
        for band in self._bands:
            band['z1'] = 0.0
            band['z2'] = 0.0

    @staticmethod
    def _peaking_coeffs(rate, freq, q, gain_db):
        w0 = 2.0 * math.pi * freq / rate
        alpha = math.sin(w0) / (2.0 * q)
        cos_w0 = math.cos(w0)
        a = 10.0 ** (gain_db / 40.0)
        b0 = 1.0 + alpha * a
        b1 = -2.0 * cos_w0
        b2 = 1.0 - alpha * a
        a0 = 1.0 + alpha / a
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha / a
        return b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0

    def _configure(self, rate):
        self._rate = rate
        self._bands = []
        for freq, q, gain_db in self.BANDS:
            f = max(60.0, min(float(freq), rate * 0.45))
            b0, b1, b2, a1, a2 = self._peaking_coeffs(rate, f, q, gain_db)
            self._bands.append({'b': (b0, b1, b2), 'a': (a1, a2), 'z1': 0.0, 'z2': 0.0})

    def process(self, samples, rate):
        if self._rate != rate:
            self._configure(rate)
        if not self._bands:
            return samples
        values = samples.astype(np.float32).tolist()
        for band in self._bands:
            b0, b1, b2 = band['b']
            a1, a2 = band['a']
            z1 = band['z1']
            z2 = band['z2']
            for i, x in enumerate(values):
                y = b0 * x + z1
                z1 = b1 * x - a1 * y + z2
                z2 = b2 * x - a2 * y
                values[i] = y
            band['z1'] = z1
            band['z2'] = z2
        return np.asarray(values, dtype=np.float32)


def _soft_limit(samples):
    """Smooth tanh saturation: keeps loudness high with less harsh clipping."""
    return np.tanh(samples / 32768.0) * 32767.0


def process_audio_chunk(
    audio_bytes,
    sample_rate=None,
    volume_factor=None,
    muted=None,
    voice_boost=None,
    voice_state=None,
    crossover_enabled=None,
    crossover_freq=None,
    filter_state=None,
):
    """Convert mono int16 PCM bytes to stereo int16 PCM bytes with gain/mute/optional crossover.

    Returns (stereo_bytes, metrics_dict).
    """
    if np is None:
        raise RuntimeError("numpy is required for audio processing")

    rate = RATE if sample_rate is None else sample_rate
    vol = VOLUME_FACTOR if volume_factor is None else volume_factor
    is_muted = MUTED if muted is None else muted
    use_voice_boost = VOICE_BOOST_ENABLED if voice_boost is None else bool(voice_boost)
    use_crossover = CROSSOVER_ENABLED if crossover_enabled is None else crossover_enabled
    cutoff = CROSSOVER_FREQ if crossover_freq is None else crossover_freq

    audio_array = np.frombuffer(audio_bytes, dtype=np.int16)
    num_samples = audio_array.size
    if num_samples == 0:
        return b'', {'rms': 0.0, 'peak': 0.0, 'low_rms': 0.0, 'high_rms': 0.0, 'values': []}

    mono_f = audio_array.astype(np.float32)
    rms = float(min(np.sqrt(np.mean(mono_f ** 2)) / 32768.0, 1.0))
    peak = float(min(np.abs(mono_f).max() / 32768.0, 1.0))

    def _downsample_signed(arr, target=128):
        if arr.size <= target:
            return arr.tolist()
        idx = np.linspace(0, arr.size - 1, target).astype(np.int32)
        return arr[idx].tolist()

    if is_muted or vol == 0.0:
        stereo = np.zeros(num_samples * 2, dtype=np.int16)
        return stereo.tobytes(), {
            'rms': rms,
            'peak': peak,
            'out_rms': 0.0,
            'out_peak': 0.0,
            'low_rms': 0.0,
            'high_rms': 0.0,
            'crossover': bool(use_crossover),
            'values': _downsample_signed(audio_array, 128),
        }

    scaled = mono_f * float(vol)

    if use_voice_boost and rate > 0:
        if voice_state is None:
            voice_state = VoiceBoostState()
        scaled = voice_state.process(scaled, rate)

    if use_crossover and rate > 0:
        if filter_state is None:
            filter_state = CrossoverState()
        cutoff = max(60.0, min(float(cutoff), rate * 0.45))
        dt = 1.0 / float(rate)
        rc = 1.0 / (2.0 * math.pi * cutoff)
        alpha = dt / (rc + dt)

        lp1 = filter_state.lp1
        lp2 = filter_state.lp2
        left_list = [0.0] * num_samples
        right_list = [0.0] * num_samples
        for i, sample in enumerate(scaled.tolist()):
            lp1 += alpha * (sample - lp1)
            lp2 += alpha * (lp1 - lp2)
            left_list[i] = lp2
            right_list[i] = sample - lp2
        filter_state.lp1 = lp1
        filter_state.lp2 = lp2

        left = np.array(left_list, dtype=np.float32)
        right = np.array(right_list, dtype=np.float32)
        left_clipped = _soft_limit(left).astype(np.int16)
        right_clipped = _soft_limit(right).astype(np.int16)

        stereo = np.empty(num_samples * 2, dtype=np.int16)
        stereo[0::2] = left_clipped   # Left channel: low frequency (chest)
        stereo[1::2] = right_clipped  # Right channel: mid/high frequency (clavicle)

        combined_clipped = _soft_limit(left + right).astype(np.int16)
        out_rms = float(min(np.sqrt(np.mean(combined_clipped.astype(np.float32) ** 2)) / 32768.0, 1.0))
        out_peak = float(min(np.abs(combined_clipped.astype(np.float32)).max() / 32768.0, 1.0))
        low_rms = float(min(np.sqrt(np.mean(left_clipped.astype(np.float32) ** 2)) / 32768.0, 1.0))
        high_rms = float(min(np.sqrt(np.mean(right_clipped.astype(np.float32) ** 2)) / 32768.0, 1.0))
        display_arr = combined_clipped
    else:
        clipped = _soft_limit(scaled).astype(np.int16)
        stereo = np.repeat(clipped, 2)
        out_rms = float(min(np.sqrt(np.mean(clipped.astype(np.float32) ** 2)) / 32768.0, 1.0))
        out_peak = float(min(np.abs(clipped.astype(np.float32)).max() / 32768.0, 1.0))
        low_rms = out_rms
        high_rms = out_rms
        display_arr = clipped

    return stereo.tobytes(), {
        'rms': rms,
        'peak': peak,
        'out_rms': out_rms,
        'out_peak': out_peak,
        'low_rms': low_rms,
        'high_rms': high_rms,
        'crossover': bool(use_crossover),
        'values': _downsample_signed(display_arr, 128),
    }

def log_message(msg):
    """Add a message to the log with timestamp"""
    timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
    log_entry = f"{timestamp} - {msg}"
    with log_lock:
        log_messages.append(log_entry)
    
    # Optionally log to file
    if LOG_TO_FILE:
        try:
            with open(LOG_FILE_PATH, 'a', encoding='utf-8') as f:
                f.write(log_entry + '\n')
        except Exception:
            pass  # Silently fail if file logging fails

def device_sender_thread(device):
    """Thread function to send UDP audio packets and track non-blocking ACKs/RTT."""
    device_name = device['name']
    target = (device['ip'], device['port'])
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    device_sockets[device_name] = sock

    with stats_lock:
        device_stats.setdefault(device_name, _new_device_stat(device_name))

    pending_acks = deque(maxlen=64)
    last_reported_status = None
    ack_expiry_s = max(ACK_TIMEOUT * 10.0, 0.5)
    last_control_sent = 0.0
    last_send_error_log = 0.0
    last_socket_reset = 0.0

    def send_control_if_due(force=False):
        nonlocal last_control_sent
        now_ctrl = time.time()
        if force or (now_ctrl - last_control_sent) >= 1.0:
            last_control_sent = now_ctrl
            send_device_crossover_control(device, CROSSOVER_ENABLED)

    def drain_acks():
        nonlocal last_reported_status
        now_perf = time.perf_counter()
        while True:
            try:
                _data, pair_addr = sock.recvfrom(64)
            except (BlockingIOError, InterruptedError, socket.timeout):
                break
            except OSError:
                break

            if pair_addr[0] != device['ip']:
                continue

            # Parse extended ACK ("OK|3AMP|CROSSOVER"); legacy firmware sends just "OK"
            ack_text = _data.decode('utf-8', errors='ignore').strip() if isinstance(_data, (bytes, bytearray)) else str(_data).strip()
            ack_parts = ack_text.split('|')
            firmware = ack_parts[1].strip().lower() if len(ack_parts) >= 2 and ack_parts[1].strip() else 'classic'
            capabilities = []
            if len(ack_parts) >= 3 and ack_parts[2].strip():
                capabilities = [c.strip().lower() for c in ack_parts[2].split(',') if c.strip()]
            firmware_version = ack_parts[3].strip() if len(ack_parts) >= 4 else ''
            crossover_supported = 'crossover' in capabilities

            now_wall = time.time()
            prev_ack_time = None
            prev_status = None
            with stats_lock:
                prev_st = device_stats.get(device_name)
                if prev_st is not None:
                    prev_ack_time = prev_st.get('last_ack_time')
                    prev_status = prev_st.get('status')

            # A >250 ms ACK gap clears pending RTT timestamps, but MUST NOT
            # reset the packet-loss window: short outages are exactly the loss
            # we want the UI to report. Only a true reconnect/timeout resets it.
            ack_gap = prev_ack_time is None or (now_wall - prev_ack_time) > 0.25
            if ack_gap:
                pending_acks.clear()
            true_reconnect = (
                prev_ack_time is None
                or prev_status == 'timeout'
                or (now_wall - prev_ack_time) > 3.0
            )

            # Drop expired timestamps before matching
            while pending_acks and (now_perf - pending_acks[0]) > ack_expiry_s:
                pending_acks.popleft()

            rtt_ms = None
            if pending_acks:
                # Packets are paced (~1 in flight at a time), so the newest
                # timestamp matches the ACK that just arrived. Using the oldest
                # left stale lost-ACK timestamps in the queue forever, which
                # made RTT creep from ~5ms to ~70ms over time.
                sent_at = pending_acks.pop()
                rtt_ms = max(0.0, (now_perf - sent_at) * 1000.0)

            rssi_dbm = None
            buffer_level = None
            try:
                if len(ack_parts) >= 5 and ack_parts[4].strip():
                    rssi_dbm = int(ack_parts[4].strip())
                if len(ack_parts) >= 6 and ack_parts[5].strip():
                    buffer_level = int(ack_parts[5].strip())
            except ValueError:
                rssi_dbm = None
                buffer_level = None

            with stats_lock:
                st = device_stats.setdefault(device_name, _new_device_stat(device_name))
                if true_reconnect:
                    # Start a clean link-quality window on real reconnection so
                    # packets sent while offline do not count as current loss.
                    st['window_start'] = now_wall
                    st['window_sent'] = 0
                    st['window_acked'] = 0
                    st['window_loss_pct'] = 0.0
                st['packets_acked'] += 1
                st['window_acked'] = st.get('window_acked', 0) + 1
                st['consecutive_timeouts'] = 0
                st['last_ack_time'] = now_wall
                st['last_error'] = None
                if rssi_dbm is not None:
                    st['rssi_dbm'] = rssi_dbm
                if buffer_level is not None:
                    st['buffer_level'] = buffer_level
                st['firmware'] = firmware
                st['firmware_version'] = firmware_version
                st['capabilities'] = capabilities
                st['crossover_supported'] = crossover_supported
                device['firmware'] = firmware
                device['firmware_version'] = firmware_version
                device['capabilities'] = capabilities
                device['crossover_supported'] = crossover_supported
                if st['status'] != 'connected':
                    st['avg_rtt_ms'] = None
                st['status'] = 'connected'
                if rtt_ms is not None:
                    st['last_rtt_ms'] = rtt_ms
                    if st['avg_rtt_ms'] is None:
                        st['avg_rtt_ms'] = rtt_ms
                    else:
                        st['avg_rtt_ms'] = st['avg_rtt_ms'] * 0.8 + rtt_ms * 0.2

            if last_reported_status != 'connected':
                last_reported_status = 'connected'
                rtt_note = f" (RTT {rtt_ms:.1f} ms)" if rtt_ms is not None else ""
                log_message(f"Device online: {device_name}{rtt_note}")

        # Expire unacknowledged sends without blocking playback
        expired = 0
        while pending_acks and (now_perf - pending_acks[0]) > ack_expiry_s:
            pending_acks.popleft()
            expired += 1
        if expired > 0:
            became_timeout = False
            now_expire = time.time()
            with stats_lock:
                st = device_stats.setdefault(device_name, _new_device_stat(device_name))
                st['consecutive_timeouts'] += expired
                ack_too_old = (st['last_ack_time'] is None or (now_expire - st['last_ack_time']) > 1.5)
                if st['consecutive_timeouts'] >= 3 and ack_too_old and st['status'] != 'timeout':
                    st['status'] = 'timeout'
                    became_timeout = True
            if became_timeout and last_reported_status != 'timeout':
                last_reported_status = 'timeout'
                log_message(f"No response from {device_name}")

    q = device_queues.get(device_name)
    next_send_time = time.perf_counter()
    try:
        send_control_if_due(force=True)

        # Pre-fill the receiver's ring buffer with a short silence cushion.
        # Sender and I2S playback rates are nearly equal, so the ring normally
        # hovers near empty and any 100-300 ms Wi-Fi gap causes an audible/feelable
        # underrun. Pushing silence at 3x realtime fills ~1.25 s of jitter cushion
        # before live audio starts. Latency increases, but stability improves a lot.
        if q is not None and not stop_threads:
            try:
                prefill_bytes = max(4, (min(int(PACKET_BYTES), 512) // 4) * 4)
                if prefill_bytes >= 4:
                    prefill_dur = (prefill_bytes / 4.0) / max(1, RATE)
                    cushion_s = 0.08 if LOW_LATENCY_MODE else 1.25
                    prefill_target = int(round(cushion_s / prefill_dur))
                    prefill_target = max(1, min(80, prefill_target))
                    speed = 3.0
                    prefill_count = int(math.ceil(prefill_target * speed / (speed - 1.0)))
                    prefill_interval = max(0.001, prefill_dur / speed)
                    prefill_payload = b'\x00' * prefill_bytes
                    for _ in range(prefill_count):
                        if stop_threads:
                            break
                        try:
                            sent_perf = time.perf_counter()
                            sock.sendto(prefill_payload, target)
                            pending_acks.append(sent_perf)
                            with stats_lock:
                                st = device_stats.setdefault(device_name, _new_device_stat(device_name))
                                st['packets_sent'] += 1
                                st['window_sent'] = st.get('window_sent', 0) + 1
                        except Exception:
                            break
                        drain_acks()
                        wait = prefill_interval - (time.perf_counter() - sent_perf)
                        if wait > 0:
                            try:
                                select.select([sock], [], [], wait)
                            except (OSError, ValueError):
                                time.sleep(wait)
                            drain_acks()
                    if prefill_count > 0:
                        log_message(f"Pre-filled {prefill_bytes}B cushion for {device_name}")
            except Exception:
                pass
        next_send_time = time.perf_counter()

        while not stop_threads and q is not None:
            send_control_if_due()
            chunk = None
            try:
                chunk = q.get_nowait()
            except Empty:
                # Wait briefly for either an outgoing chunk or an incoming ACK.
                # The short select timeout keeps ACK/RTT measurement crisp
                # (previously a 20 ms queue wait added up to ~20 ms of RTT).
                try:
                    select.select([sock], [], [], 0.003)
                except (OSError, ValueError):
                    time.sleep(0.003)
                drain_acks()
                continue

            if chunk is None:  # Sentinel value to stop the thread
                break

            device_volume = float(device.get('volume', 1.0))
            if device_volume != 1.0 and np is not None and len(chunk) >= 2:
                try:
                    samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) * device_volume
                    chunk = np.clip(samples, -32768.0, 32767.0).astype(np.int16).tobytes()
                except Exception:
                    pass

            # Pace each packet by its own audio duration (e.g. 10ms low-latency
            # loopback chunks or 16ms 512-byte packets) so the vest receives a
            # smooth stream without bursts.
            chunk_interval_s = max(0.002, (len(chunk) / 4.0) / max(1, RATE))
            now = time.perf_counter()
            if now < next_send_time:
                while not stop_threads and time.perf_counter() < next_send_time:
                    remaining = next_send_time - time.perf_counter()
                    if remaining <= 0:
                        break
                    try:
                        select.select([sock], [], [], min(remaining, 0.02))
                    except (OSError, ValueError):
                        time.sleep(min(remaining, 0.02))
                    drain_acks()
            elif now - next_send_time > 0.05:
                # Resync after an idle gap rather than bursting to catch up.
                next_send_time = now

            # Drain any ACKs that arrived before sending the next packet
            drain_acks()

            try:
                sent_perf = time.perf_counter()
                sock.sendto(chunk, target)
                pending_acks.append(sent_perf)
                with stats_lock:
                    st = device_stats.setdefault(device_name, _new_device_stat(device_name))
                    st['packets_sent'] += 1
                    st['window_sent'] = st.get('window_sent', 0) + 1
            except BlockingIOError:
                with stats_lock:
                    st = device_stats.setdefault(device_name, _new_device_stat(device_name))
                    st['packets_dropped'] += 1
                    st['last_error'] = 'Send buffer full'
            except Exception as e:
                err_now = time.time()
                with stats_lock:
                    st = device_stats.setdefault(device_name, _new_device_stat(device_name))
                    st['last_error'] = str(e)
                    st['last_error_time'] = err_now
                    st['status'] = 'error'
                if err_now - last_send_error_log >= 1.0:
                    last_send_error_log = err_now
                    log_message(f"Error sending to {device_name}: {e}")
                # A long-lived UDP socket can stay stuck on a stale route error
                # (e.g. EHOSTUNREACH after a Wi-Fi/route change). Reopen it
                # periodically while errors persist so sending can recover.
                if err_now - last_socket_reset >= 1.0:
                    last_socket_reset = err_now
                    try:
                        new_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        new_sock.setblocking(False)
                        old_sock = sock
                        sock = new_sock
                        device_sockets[device_name] = new_sock
                        try:
                            old_sock.close()
                        except OSError:
                            pass
                    except OSError:
                        pass

            sent_now = time.perf_counter()
            if sent_now - next_send_time > 0.05:
                next_send_time = sent_now + chunk_interval_s
            else:
                next_send_time += chunk_interval_s
            drain_acks()
    finally:
        drain_acks()
        device_sockets.pop(device_name, None)
        sock.close()

# Lazy PyAudio initialization (avoids double init when imported by web_sender)
audio = None

def get_audio_instance():
    """Return a shared PyAudio instance, initializing it lazily."""
    global audio
    if pyaudio is None:
        raise RuntimeError("PyAudio is not installed")
    if audio is None:
        audio = pyaudio.PyAudio()
    return audio

def list_audio_devices():
    """List audio inputs (PyAudio microphones + soundcard system loopback devices)."""
    devices = []
    if pyaudio is not None:
        try:
            pa = get_audio_instance()
            for i in range(pa.get_device_count()):
                device_info = pa.get_device_info_by_index(i)
                if device_info['maxInputChannels'] > 0:
                    name = device_info['name']
                    lower_name = name.lower()
                    devices.append({
                        'index': i,
                        'name': name,
                        'is_virtual': any(tok in lower_name for tok in ('soundflower', 'blackhole', 'vb-cable', 'cable output', 'loopback')),
                        'is_loopback': False,
                    })
        except Exception:
            pass

    if sc is not None:
        try:
            all_mics = sc.all_microphones(include_loopback=True)
        except Exception:
            all_mics = []

        virtual_tokens = ('soundflower', 'blackhole', 'vb-cable', 'cable output', 'loopback')

        idx = LOOPBACK_INDEX_BASE
        for mic in all_mics:
            if getattr(mic, 'isloopback', False):
                devices.append({
                    'index': idx,
                    'id': mic.id,
                    'name': mic.name,
                    'raw_name': mic.name,
                    'is_virtual': True,
                    'is_loopback': True,
                    'is_soundcard': True,
                })
                idx += 1

        # Physical microphones + virtual loopback devices (BlackHole/Soundflower)
        # via soundcard. Works without PyAudio in the packaged app; virtual device
        # names must still be flagged so auto-setup prefers them for system audio.
        mic_idx = SOUNDCARD_MIC_INDEX_BASE
        for mic in all_mics:
            if getattr(mic, 'isloopback', False):
                continue
            lower_name = str(mic.name).lower()
            devices.append({
                'index': mic_idx,
                'id': mic.id,
                'name': mic.name,
                'raw_name': mic.name,
                'is_virtual': any(tok in lower_name for tok in virtual_tokens),
                'is_loopback': False,
                'is_soundcard': True,
            })
            mic_idx += 1
    return devices


class SoundCardLoopbackStream:
    """PyAudio-like read() wrapper around a soundcard recorder (loopback or mic)."""

    def __init__(self, mic_id, rate, channels=1):
        if sc is None:
            raise RuntimeError("soundcard 未安装，无法使用系统扬声器回环")
        if np is None:
            raise RuntimeError("numpy 未安装，无法处理系统扬声器回环")
        self.mic = sc.get_microphone(id=mic_id, include_loopback=True)
        self.channels = channels
        self.recorder = self.mic.recorder(samplerate=rate, channels=channels)
        self.recorder.__enter__()

    def _to_pcm_bytes(self, data):
        if data is None or len(data) == 0:
            return b''
        if data.ndim > 1:
            mono = data.mean(axis=1)
        else:
            mono = data
        pcm = np.clip(mono * 32767.0, -32768, 32767).astype(np.int16)
        return pcm.tobytes()

    def read(self, frames, exception_on_overflow=False):
        return self._to_pcm_bytes(self.recorder.record(numframes=frames))

    def read_available(self):
        """Return whatever WASAPI loopback has right now (lowest capture latency)."""
        return self._to_pcm_bytes(self.recorder.record(numframes=None))

    def stop_stream(self):
        try:
            self.recorder.__exit__(None, None, None)
        except Exception:
            pass

    def close(self):
        self.stop_stream()


def open_audio_input_stream(device, rate, chunk, channels=1, py_audio_format=None):
    """Open either a soundcard stream (loopback/mic) or a PyAudio input stream."""
    if device.get('is_loopback') or device.get('is_soundcard'):
        return SoundCardLoopbackStream(device['id'], rate, channels)
    pa = get_audio_instance()
    fmt = py_audio_format if py_audio_format is not None else FORMAT
    return pa.open(
        format=fmt,
        channels=channels,
        rate=rate,
        input=True,
        input_device_index=device['index'],
        frames_per_buffer=chunk,
    )

def select_audio_device():
    """Let user select the audio input device"""
    devices = list_audio_devices()

    # Rainbow colors for each line
    colors = [
        '\033[38;5;196m',  # red
        '\033[38;5;214m',  # orange
        '\033[38;5;226m',  # yellow
        '\033[38;5;46m',   # green
        '\033[38;5;21m',   # blue
        '\033[38;5;129m',  # purple
        '\033[38;5;201m',  # pink
        '\033[38;5;196m',  # red
        '\033[38;5;226m',  # yellow
        '\033[38;5;46m',   # green
        '\033[38;5;21m',   # blue
    ]
    reset = '\033[0m'
    
    logo = [
        "    ___             ___          _____                __         ",
        "   /   | __  ______/ (_____     / ___/___  ____  ____/ ___  _____",
        r"  / /| |/ / / / __  / / __ \    \__ \/ _ \/ __ \/ __  / _ \/ ___/",
        " / ___ / /_/ / /_/ / / /_/ /   ___/ /  __/ / / / /_/ /  __/ /    ",
        r"/_/  |_\__,_/\__,_/_/\____/   /____/\___/_/ /_/\__,_/\___/_/     ",
        "   _________            __                                       ",
        "  / ____/ (____  ____  / /_                                      ",
        r" / /   / / / _ \/ __ \/ __/                                      ", 
        "/ /___/ / /  __/ / / / /_                                        ",
        r"\____/_/_/\___/_/ /_/\__/                                        ",
        "                                                               "
    ]
    # Print each line with its corresponding color
    for line, color in zip(logo, colors):
        print(f"{color}{line}{reset}")
    
    print("\nAvailable audio input devices:")
    print("-" * 50)
    for i, device in enumerate(devices):
        device_type = "Virtual Device" if device['is_virtual'] else "Physical Device"
        print(f"{i+1}. {device['name']} ({device_type})")
    print("-" * 50)
    
    while True:
        try:
            choice = input("Select device number (or press Enter for default based on AUDIO_SOURCE): ")
            if not choice:  # User pressed Enter
                # Find default device based on AUDIO_SOURCE
                if AUDIO_SOURCE == 'blackhole':
                    for device in devices:
                        if device['is_virtual']:
                            return device['index']
                    print("No virtual audio device found. Please install BlackHole or Soundflower.")
                    sys.exit(1)
                else:  # microphone
                    # Find first non-virtual device
                    for device in devices:
                        if not device['is_virtual']:
                            return device['index']
                    return None  # Use system default if no suitable device found
            
            choice = int(choice)
            if 1 <= choice <= len(devices):
                return devices[choice-1]['index']
            print("Invalid choice. Please try again.")
        except ValueError:
            print("Please enter a valid number.")

# Audio stream will be initialized in send_audio()
stream = None
device_index = None

_packet_buffer = bytearray()


def reset_send_buffer():
    """Clear any partial packet bytes (call when a stream starts/stops)."""
    global _packet_buffer
    _packet_buffer = bytearray()


def send(data):
    """Coalesce PCM into fixed-size UDP packets.

    Loopback capture delivers small chunks (~340 bytes / 10ms). Sending each
    one as its own UDP datagram creates ~94 packets/s; coalescing up to
    PACKET_BYTES (512 bytes = 16ms) cuts that to 62.5 packets/s, reducing
    Wi-Fi airtime and loss/jitter.
    """
    packet_size = max(4, (int(PACKET_BYTES) // 4) * 4)
    _packet_buffer.extend(data)

    while len(_packet_buffer) >= packet_size:
        chunk = bytes(_packet_buffer[:packet_size])
        del _packet_buffer[:packet_size]

        # Queue the chunk for all devices without stalling the capture loop
        for device in list(DEVICES):
            name = device['name']
            q = device_queues.get(name)
            if q is None:
                continue
            try:
                q.put_nowait(chunk)
            except Full:
                now = time.time()
                should_log = False
                with stats_lock:
                    st = device_stats.setdefault(name, _new_device_stat(name))
                    st['packets_dropped'] += 1
                    if now - st['last_drop_time'] >= 1.0:
                        should_log = True
                    st['last_drop_time'] = now
                    st['status'] = 'buffer_full'
                if should_log:
                    log_message(f"Queue full for {name}, dropping chunk")

def toggle_input_source(stdscr):
    """Toggle between BlackHole and Microphone input"""
    global AUDIO_SOURCE, config
    height, width = stdscr.getmaxyx()
    
    # Create window
    select_win = curses.newwin(7, width - 4, height - 9, 2)
    select_win.box()
    select_win.addstr(1, 2, "Select Audio Input Source:")
    select_win.addstr(2, 2, "1. BlackHole/Soundflower (System Audio)")
    select_win.addstr(3, 2, "2. Microphone")
    select_win.addstr(5, 2, "Current: " + ("BlackHole" if AUDIO_SOURCE == 'blackhole' else "Microphone"))
    select_win.refresh()
    
    try:
        while True:
            ch = select_win.getch()
            if ch == ord('1'):
                AUDIO_SOURCE = 'blackhole'
                config['audio']['audio_source'] = 'blackhole'
                save_config(config)
                break
            elif ch == ord('2'):
                AUDIO_SOURCE = 'microphone'
                config['audio']['audio_source'] = 'microphone'
                save_config(config)
                break
            elif ch == 27:  # ESC
                break
    except curses.error:
        pass

def configure_devices(stdscr):
    """Device configuration UI"""
    curses.start_color()
    curses.init_pair(1, curses.COLOR_GREEN, curses.COLOR_BLACK)
    curses.init_pair(2, curses.COLOR_RED, curses.COLOR_BLACK)
    curses.init_pair(3, curses.COLOR_YELLOW, curses.COLOR_BLACK)
    
    while True:
        stdscr.clear()
        height, width = stdscr.getmaxyx()
        
        # Draw title
        stdscr.addstr(0, 0, "Audio Sender Client - Device Configuration", curses.A_BOLD)
        stdscr.addstr(1, 0, "-" * (width - 1))
        
        # Show current devices
        stdscr.addstr(3, 0, "Configured Devices:", curses.A_BOLD)
        for i, device in enumerate(DEVICES):
            stdscr.addstr(4 + i, 2, f"{i+1}. {device['name']} - {device['ip']}:{device['port']}")
        
        # Show menu
        menu_start = 5 + len(DEVICES)
        stdscr.addstr(menu_start, 0, "-" * (width - 1))
        stdscr.addstr(menu_start + 1, 0, "Menu:", curses.A_BOLD)
        stdscr.addstr(menu_start + 2, 2, "a - Add new device")
        stdscr.addstr(menu_start + 3, 2, "s - Scan for devices (auto-discovery)")
        stdscr.addstr(menu_start + 4, 2, "e - Edit device")
        stdscr.addstr(menu_start + 5, 2, "d - Delete device")
        stdscr.addstr(menu_start + 6, 2, "S - Start streaming")
        stdscr.addstr(menu_start + 7, 2, "q - Quit")
        
        stdscr.refresh()
        
        # Handle input
        try:
            key = stdscr.getch()
            if key == ord('q'):
                return False  # Don't start streaming
            elif key == ord('S') and len(DEVICES) > 0:
                return True   # Start streaming
            elif key == ord('a'):
                add_device(stdscr)
            elif key == ord('s'):
                scan_devices(stdscr)
            elif key == ord('e'):
                edit_device(stdscr)
            elif key == ord('d'):
                delete_device(stdscr)
        except curses.error:
            pass

def add_device(stdscr):
    """Add a new device UI"""
    global DEVICES, config
    curses.noecho()  # Disable automatic echo
    curses.curs_set(1)
    height, width = stdscr.getmaxyx()
    
    # Enable handling of escape sequences
    stdscr.keypad(True)
    
    # Draw input form
    form_win = curses.newwin(9, width - 4, height - 11, 2)
    form_win.box()
    form_win.addstr(1, 2, "Add New Device")
    form_win.addstr(2, 2, "Name: ")
    form_win.addstr(3, 2, "IP: ")
    form_win.addstr(4, 2, "Port: ")
    form_win.addstr(6, 2, "Press ESC to cancel", curses.A_DIM)
    form_win.refresh()
    
    # Get input
    name = ""
    ip = ""
    port = ""
    
    try:
        # Get name
        form_win.addstr(2, 8, " " * 30)  # Clear line
        name_pos = 0
        while True:
            form_win.move(2, 8 + name_pos)
            ch = form_win.getch()
            if ch == 27:  # ESC
                return
            elif ch == 10:  # Enter
                if name:  # Only proceed if name is not empty
                    break
            elif ch == 127 or ch == 263:  # Backspace/Delete
                if name_pos > 0:
                    name = name[:-1]
                    name_pos -= 1
                    form_win.addstr(2, 8 + name_pos, " ")
                    form_win.move(2, 8 + name_pos)
            elif ch >= 32 and ch < 127 and name_pos < 20:  # Printable characters
                name += chr(ch)
                form_win.addch(ch)
                name_pos += 1
            form_win.refresh()
        
        # Get IP
        form_win.addstr(3, 6, " " * 30)  # Clear line
        ip_pos = 0
        while True:
            form_win.move(3, 6 + ip_pos)
            ch = form_win.getch()
            if ch == 27:  # ESC
                return
            elif ch == 10:  # Enter
                if ip:  # Only proceed if IP is not empty
                    break
            elif ch == 127 or ch == 263:  # Backspace/Delete
                if ip_pos > 0:
                    ip = ip[:-1]
                    ip_pos -= 1
                    form_win.addstr(3, 6 + ip_pos, " ")
                    form_win.move(3, 6 + ip_pos)
            elif ch >= 32 and ch < 127 and ip_pos < 15:  # Printable characters
                ip += chr(ch)
                form_win.addch(ch)
                ip_pos += 1
            form_win.refresh()
        
        # Get port
        form_win.addstr(4, 8, " " * 10)  # Clear line
        port_pos = 0
        while True:
            form_win.move(4, 8 + port_pos)
            ch = form_win.getch()
            if ch == 27:  # ESC
                return
            elif ch == 10:  # Enter
                if port:  # Only proceed if port is not empty
                    break
            elif ch == 127 or ch == 263:  # Backspace/Delete
                if port_pos > 0:
                    port = port[:-1]
                    port_pos -= 1
                    form_win.addstr(4, 8 + port_pos, " ")
                    form_win.move(4, 8 + port_pos)
            elif ch >= 48 and ch <= 57 and port_pos < 5:  # Numbers only
                port += chr(ch)
                form_win.addch(ch)
                port_pos += 1
            form_win.refresh()
        
        if name and ip and port:
            try:
                port = int(port)
                DEVICES.append({'name': name, 'ip': ip, 'port': port})
                # Save configuration
                config['devices'] = DEVICES
                save_config(config)
            except ValueError:
                form_win.addstr(6, 2, "Invalid port number!", curses.color_pair(2))
                form_win.refresh()
                form_win.getch()
    except curses.error:
        pass
    
    curses.noecho()
    curses.curs_set(0)

def edit_device(stdscr):
    """Edit existing device UI"""
    global DEVICES, config
    if not DEVICES:
        return
        
    curses.noecho()  # Disable automatic echo
    curses.curs_set(1)
    height, width = stdscr.getmaxyx()
    
    # Select device
    select_win = curses.newwin(len(DEVICES) + 4, width - 4, height - len(DEVICES) - 6, 2)
    select_win.box()
    select_win.addstr(1, 2, "Select device number to edit (1-" + str(len(DEVICES)) + "): ")
    select_win.refresh()
    
    try:
        # Get device number
        select_win.move(1, 40)
        idx_str = ""
        while True:
            ch = select_win.getch()
            if ch == 27:  # ESC
                return
            elif ch == 10:  # Enter
                if idx_str:
                    break
            elif ch == 127 or ch == 263:  # Backspace/Delete
                if idx_str:
                    idx_str = idx_str[:-1]
                    select_win.addstr(1, 40 + len(idx_str), " ")
                    select_win.move(1, 40 + len(idx_str))
            elif ch >= 48 and ch <= 57 and len(idx_str) < 2:  # Numbers only
                idx_str += chr(ch)
                select_win.addch(ch)
            select_win.refresh()
            
        idx = int(idx_str) - 1
        
        if 0 <= idx < len(DEVICES):
            device = DEVICES[idx]
            form_win = curses.newwin(9, width - 4, height - 11, 2)
            form_win.box()
            form_win.addstr(1, 2, f"Edit Device {idx + 1}")
            form_win.addstr(2, 2, f"Name [{device['name']}]: ")
            form_win.addstr(3, 2, f"IP [{device['ip']}]: ")
            form_win.addstr(4, 2, f"Port [{device['port']}]: ")
            form_win.addstr(6, 2, "Press ESC to cancel, Enter to keep current value", curses.A_DIM)
            form_win.refresh()
            
            # Get new name
            name_start = len(device['name']) + 10
            form_win.move(2, name_start)
            new_name = ""
            name_pos = 0
            while True:
                form_win.move(2, name_start + name_pos)
                ch = form_win.getch()
                if ch == 27:  # ESC
                    return
                elif ch == 10:  # Enter
                    break
                elif ch == 127 or ch == 263:  # Backspace/Delete
                    if name_pos > 0:
                        new_name = new_name[:-1]
                        name_pos -= 1
                        form_win.addstr(2, name_start + name_pos, " ")
                        form_win.move(2, name_start + name_pos)
                elif ch >= 32 and ch < 127 and name_pos < 20:  # Printable characters
                    new_name += chr(ch)
                    form_win.addch(ch)
                    name_pos += 1
                form_win.refresh()
            
            # Get new IP
            ip_start = len(device['ip']) + 8
            form_win.move(3, ip_start)
            new_ip = ""
            ip_pos = 0
            while True:
                form_win.move(3, ip_start + ip_pos)
                ch = form_win.getch()
                if ch == 27:  # ESC
                    return
                elif ch == 10:  # Enter
                    break
                elif ch == 127 or ch == 263:  # Backspace/Delete
                    if ip_pos > 0:
                        new_ip = new_ip[:-1]
                        ip_pos -= 1
                        form_win.addstr(3, ip_start + ip_pos, " ")
                        form_win.move(3, ip_start + ip_pos)
                elif ch >= 32 and ch < 127 and ip_pos < 15:  # Printable characters
                    new_ip += chr(ch)
                    form_win.addch(ch)
                    ip_pos += 1
                form_win.refresh()
            
            # Get new port
            port_start = len(str(device['port'])) + 10
            form_win.move(4, port_start)
            new_port = ""
            port_pos = 0
            while True:
                form_win.move(4, port_start + port_pos)
                ch = form_win.getch()
                if ch == 27:  # ESC
                    return
                elif ch == 10:  # Enter
                    break
                elif ch == 127 or ch == 263:  # Backspace/Delete
                    if port_pos > 0:
                        new_port = new_port[:-1]
                        port_pos -= 1
                        form_win.addstr(4, port_start + port_pos, " ")
                        form_win.move(4, port_start + port_pos)
                elif ch >= 48 and ch <= 57 and port_pos < 5:  # Numbers only
                    new_port += chr(ch)
                    form_win.addch(ch)
                    port_pos += 1
                form_win.refresh()
            
            changed = False
            if new_name:
                device['name'] = new_name
                changed = True
            if new_ip:
                device['ip'] = new_ip
                changed = True
            if new_port:
                try:
                    port_val = int(new_port)
                    if not 1 <= port_val <= 65535:
                        raise ValueError("out of range")
                    device['port'] = port_val
                    changed = True
                except ValueError:
                    form_win.addstr(7, 2, "Invalid port number!", curses.color_pair(2))
                    form_win.refresh()
                    form_win.getch()
            if changed:
                config['devices'] = DEVICES
                save_config(config)
    except (ValueError, curses.error):
        pass
    
    curses.noecho()
    curses.curs_set(0)

def delete_device(stdscr):
    """Delete device UI"""
    global DEVICES, config
    if not DEVICES:
        return
        
    curses.echo()
    curses.curs_set(1)
    height, width = stdscr.getmaxyx()
    
    # Select device
    select_win = curses.newwin(len(DEVICES) + 4, width - 4, height - len(DEVICES) - 6, 2)
    select_win.box()
    select_win.addstr(1, 2, "Select device number to delete (1-" + str(len(DEVICES)) + "): ")
    select_win.refresh()
    
    try:
        select_win.move(1, 45)
        idx_str = select_win.getstr(2).decode('utf-8')
        idx = int(idx_str) - 1
        
        if 0 <= idx < len(DEVICES):
            del DEVICES[idx]
            # Save configuration
            config['devices'] = DEVICES
            save_config(config)
    except (ValueError, curses.error):
        pass
    
    curses.noecho()
    curses.curs_set(0)


def get_dhcp_leases():
    """Read DHCP leases from dnsmasq.leases file if it exists"""
    leases = []
    # Common locations for dnsmasq leases
    lease_files = [
        '/var/lib/misc/dnsmasq.leases',
        '/var/lib/dnsmasq/dnsmasq.leases',
        '/tmp/dhcp.leases'
    ]
    
    for lease_file in lease_files:
        if os.path.exists(lease_file):
            try:
                with open(lease_file, 'r') as f:
                    for line in f:
                        parts = line.split()
                        if len(parts) >= 4:
                            # dnsmasq.leases format: timestamp mac ip hostname client_id
                            ip = parts[2]
                            name = parts[3]
                            if name == '*':
                                name = f"Device_{ip}"
                            leases.append({
                                'name': name,
                                'ip': ip,
                                'port': 6666  # Default port
                            })
            except Exception as e:
                log_message(f"Error reading DHCP leases from {lease_file}: {e}")
    return leases

def get_arp_table():
    """Read ARP table from /proc/net/arp"""
    arp_entries = []
    if os.path.exists('/proc/net/arp'):
        try:
            with open('/proc/net/arp', 'r') as f:
                # Skip header line
                next(f)
                for line in f:
                    parts = line.split()
                    if len(parts) >= 4:
                        # /proc/net/arp format: IP HW_type Flags HW_address Mask Device
                        ip = parts[0]
                        hw_address = parts[3]
                        # Skip entries with incomplete HW address (00:00:00:00:00:00)
                        if hw_address != '00:00:00:00:00:00':
                            arp_entries.append({
                                'name': f"ARP_{ip}",
                                'ip': ip,
                                'port': 6666  # Default port
                            })
        except Exception as e:
            log_message(f"Error reading ARP table: {e}")
    return arp_entries

def _parse_discovery_message(message):
    """Parse 'SOUNDSTREAM_DISCOVERY|NAME|IP|PORT[|VARIANT|CAPS]' into a device dict."""
    if not message.startswith("SOUNDSTREAM_DISCOVERY|"):
        return None
    parts = message.strip().split('|')
    if len(parts) < 4:
        return None
    try:
        device_name = parts[1].strip()
        device_ip = parts[2].strip()
        device_port = int(parts[3].strip())
        if not device_name or not 1 <= device_port <= 65535:
            return None
        ipaddress.IPv4Address(device_ip)
        firmware = 'classic'
        capabilities = []
        if len(parts) >= 5 and parts[4].strip():
            firmware = parts[4].strip().lower()
        if len(parts) >= 6 and parts[5].strip():
            capabilities = [c.strip().lower() for c in parts[5].split(',') if c.strip()]
        firmware_version = parts[6].strip() if len(parts) >= 7 else ''
        return {
            'name': device_name,
            'ip': device_ip,
            'port': device_port,
            'firmware': firmware,
            'firmware_version': firmware_version,
            'capabilities': capabilities,
            'crossover_supported': 'crossover' in capabilities,
        }
    except ValueError:
        return None

def discover_devices(update_animation_callback=None):
    """Discover devices on the network using select() over request + broadcast sockets.

    Uses an ephemeral-port socket for active requests (so direct replies never collide
    with a local responder on Windows) plus an optional passive listener on DISCOVERY_PORT
    for periodic heartbeats, all within a single timeout window.
    """
    discovered_devices = []
    seen_devices = set()
    req_sock = None
    bcast_sock = None

    try:
        req_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        req_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        req_sock.bind(('', 0))
        req_sock.setblocking(False)

        sockets_to_poll = [req_sock]

        try:
            bcast_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            bcast_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            bcast_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            bcast_sock.bind(('', DISCOVERY_PORT))
            bcast_sock.setblocking(False)
            sockets_to_poll.append(bcast_sock)
        except OSError:
            if bcast_sock is not None:
                try:
                    bcast_sock.close()
                except OSError:
                    pass
                bcast_sock = None

        # Determine broadcast target(s); include 127.0.0.1 so local emulator always responds
        targets = {'255.255.255.255', '127.0.0.1'}
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
            s.close()
            ip_parts = local_ip.split('.')
            if len(ip_parts) == 4:
                targets.add('.'.join(ip_parts[:3]) + '.255')
        except Exception:
            pass

        discovery_request = b"SOUNDSTREAM_DISCOVERY_REQUEST"

        def send_requests():
            for target_ip in targets:
                try:
                    req_sock.sendto(discovery_request, (target_ip, DISCOVERY_PORT))
                except OSError:
                    pass

        send_requests()
        start_time = time.time()
        last_animation_update = start_time
        last_request_retry = start_time

        while True:
            remaining = DISCOVERY_TIMEOUT - (time.time() - start_time)
            if remaining <= 0:
                break

            now = time.time()
            if now - last_request_retry >= 1.0:
                send_requests()
                last_request_retry = now

            readable, _, _ = select.select(sockets_to_poll, [], [], min(0.25, remaining))
            for sock in readable:
                while True:
                    try:
                        data, _addr = sock.recvfrom(256)
                    except (BlockingIOError, InterruptedError, OSError):
                        break
                    message = data.decode('utf-8', errors='ignore')
                    device = _parse_discovery_message(message)
                    if device:
                        device_key = f"{device['ip']}:{device['port']}"
                        if device_key not in seen_devices:
                            seen_devices.add(device_key)
                            discovered_devices.append(device)
                            if update_animation_callback:
                                try:
                                    update_animation_callback(len(discovered_devices), discovered_devices.copy())
                                except TypeError:
                                    update_animation_callback(len(discovered_devices))

            if update_animation_callback and (time.time() - last_animation_update) >= 0.3:
                try:
                    update_animation_callback(len(discovered_devices), discovered_devices.copy())
                except TypeError:
                    update_animation_callback(len(discovered_devices))
                last_animation_update = time.time()

        # On Linux (e.g. Raspberry Pi router), also check DHCP leases and ARP table
        if sys.platform.startswith('linux'):
            for device in get_dhcp_leases() + get_arp_table():
                device_key = f"{device['ip']}:{device['port']}"
                if device_key not in seen_devices:
                    seen_devices.add(device_key)
                    discovered_devices.append(device)

            if update_animation_callback:
                try:
                    update_animation_callback(len(discovered_devices), discovered_devices.copy())
                except TypeError:
                    update_animation_callback(len(discovered_devices))

    except Exception as e:
        log_message(f"Error during device discovery: {e}")
    finally:
        for sock in (req_sock, bcast_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    return discovered_devices

def scan_devices(stdscr):
    """Scan for devices on the network"""
    height, width = stdscr.getmaxyx()
    
    # Create window for scanning
    max_devices = min(15, height - 10)  # Reserve space for header/footer
    scan_win = curses.newwin(max_devices + 6, width - 4, height - max_devices - 8, 2)
    scan_win.box()
    
    # Animation state
    animation_frame = 0
    discovered_devices_list = []
    scan_complete = False
    
    def update_animation(count=0, devices=None):
        """Update the scanning animation"""
        nonlocal animation_frame, discovered_devices_list
        
        if devices is not None:
            discovered_devices_list = devices
        
        # Clear the window content (keep box)
        for y in range(1, max_devices + 5):
            scan_win.addstr(y, 1, " " * (width - 6))
        
        # Animate dots: "", ".", "..", "..."
        dot_count = (animation_frame // 3) % 4
        dots = "." * dot_count
        animation_frame += 1
        
        # Show scanning message with animated dots
        scan_win.addstr(1, 2, "Scanning for devices" + dots, curses.A_BOLD)
        
        # Show discovered devices count if any
        device_count = count if count > 0 else len(discovered_devices_list)
        if device_count > 0:
            scan_win.addstr(2, 2, f"Found {device_count} device(s)...")
        else:
            # Show "Waiting" with animated dots in device list area
            waiting_dots = "." * dot_count
            scan_win.addstr(3, 2, "Waiting" + waiting_dots)
        
        # Show discovered devices as they are found
        if len(discovered_devices_list) > 0:
            scan_win.addstr(3, 2, "Discovered Devices:", curses.A_BOLD)
            scan_win.addstr(4, 2, "-" * (width - 6))
            
            for i, device in enumerate(discovered_devices_list[:max_devices]):
                device_str = f"{i+1}. {device['name']} - {device['ip']}:{device['port']}"
                scan_win.addstr(5 + i, 2, device_str[:width - 6])
        
        scan_win.refresh()
    
    # Start scanning with initial animation
    update_animation()
    
    # Start discovery in a thread so we can update animation
    import threading
    discovery_complete = threading.Event()
    discovered = []
    
    def discover_thread():
        nonlocal discovered
        
        def callback(count, devices=None):
            """Callback to update device list when devices are discovered"""
            nonlocal discovered_devices_list
            # Update the discovered devices list (this is thread-safe as we're just updating a list reference)
            if devices is not None:
                discovered_devices_list[:] = devices  # Update in place to avoid re-assignment issues
            # Note: Animation updates happen in main thread for thread safety
        
        discovered = discover_devices(callback)
        # Ensure final update with all discovered devices
        discovered_devices_list[:] = discovered
        discovery_complete.set()
    
    discovery_thread_obj = threading.Thread(target=discover_thread, daemon=True)
    discovery_thread_obj.start()
    
    # Update animation while scanning (in main thread for curses thread safety)
    last_update = time.time()
    while not discovery_complete.is_set():
        current_time = time.time()
        if current_time - last_update >= 0.3:  # Update every 300ms
            update_animation()  # This updates the animation with current discovered_devices_list
            last_update = current_time
        time.sleep(0.1)  # Small sleep to avoid busy waiting
    
    # Wait for thread to complete
    discovery_thread_obj.join(timeout=DISCOVERY_TIMEOUT + 1)
    discovered = discovered if discovered else []
    
    # Update with final discovered devices
    discovered_devices_list = discovered
    update_animation(len(discovered), discovered)
    
    # Small delay to show final state
    time.sleep(0.5)
    
    # Clear and redraw with final results
    scan_win.clear()
    scan_win.box()
    
    if not discovered:
        scan_win.addstr(1, 2, "No devices found on the network.", curses.color_pair(2))
        scan_win.addstr(2, 2, "Press any key to continue...")
        scan_win.refresh()
        scan_win.getch()
        return
    
    # Show discovered devices
    scan_win.addstr(1, 2, "Discovered Devices:", curses.A_BOLD)
    scan_win.addstr(2, 2, "-" * (width - 6))
    
    device_list = []
    for i, device in enumerate(discovered):
        device_str = f"{i+1}. {device['name']} - {device['ip']}:{device['port']}"
        scan_win.addstr(3 + i, 2, device_str)
        device_list.append(device)
        if 3 + i >= height - 4:
            break
    
    scan_win.addstr(len(discovered) + 3, 2, "-" * (width - 6))
    scan_win.addstr(len(discovered) + 4, 2, "Press device number to add, or ESC to cancel")
    scan_win.refresh()
    
    # Wait for user selection
    curses.echo()
    curses.curs_set(1)
    try:
        while True:
            ch = scan_win.getch()
            if ch == 27:  # ESC
                break
            elif ch >= ord('1') and ch <= ord('9'):
                idx = ch - ord('1')
                if 0 <= idx < len(discovered):
                    device = discovered[idx]
                    # Check if device already exists
                    exists = False
                    for existing in DEVICES:
                        if existing['ip'] == device['ip'] and existing['port'] == device['port']:
                            exists = True
                            break
                    
                    if not exists:
                        DEVICES.append(device)
                        config['devices'] = DEVICES
                        save_config(config)
                        scan_win.addstr(len(discovered) + 5, 2, f"Added {device['name']}!", curses.color_pair(1))
                    else:
                        scan_win.addstr(len(discovered) + 5, 2, "Device already exists!", curses.color_pair(2))
                    scan_win.refresh()
                    time.sleep(1)
                    break
    except curses.error:
        pass
    
    curses.noecho()
    curses.curs_set(0)

def draw_screen(stdscr, header_win, log_win):
    """Update the screen with current information"""
    # Update header
    header_win.clear()
    header_win.addstr(0, 0, "Audio Sender Client", curses.A_BOLD)
    header_win.addstr(1, 0, "-" * (curses.COLS - 1))
    header_win.addstr(2, 0, "Configured devices:")
    
    row = 3
    for device in DEVICES:
        header_win.addstr(row, 0, f"- {device['name']}: {device['ip']}:{device['port']}")
        row += 1
    
    header_win.addstr(row, 0, "-" * (curses.COLS - 1))
    header_win.refresh()
    
    # Update log window with latest messages
    log_win.clear()
    with log_lock:
        messages = list(log_messages)
    
    # Calculate how many messages we can show
    height = curses.LINES - row - 1
    start_idx = max(0, len(messages) - height)
    
    for i, msg in enumerate(messages[start_idx:]):
        if i >= height:
            break
        try:
            log_win.addstr(i, 0, msg[:curses.COLS-1])
        except curses.error:
            pass
    
    log_win.refresh()

def send_audio(stdscr):
    global device_queues, device_threads, stop_threads, stream, device_index

    # Select audio device if not already selected
    if device_index is None:
        device_index = select_audio_device()

    # Open audio stream if not already open
    if stream is None:
        pa = get_audio_instance()
        stream = pa.open(
            format=FORMAT,
            channels=CHANNELS,
            rate=RATE,
            input=True,
            input_device_index=device_index,
            frames_per_buffer=CHUNK
        )

    # Set up colors
    curses.start_color()
    curses.init_pair(1, curses.COLOR_GREEN, curses.COLOR_BLACK)
    curses.init_pair(2, curses.COLOR_RED, curses.COLOR_BLACK)
    
    # Hide the cursor
    curses.curs_set(0)
    
    # Enable handling of escape sequences
    stdscr.keypad(True)
    stdscr.nodelay(1)  # Non-blocking input
    
    # Initialize queues and start sender threads for each device
    stop_threads = False
    device_queues.clear()
    device_threads.clear()
    reset_send_buffer()
    reset_device_stats()
    crossover_state = CrossoverState()
    voice_state = VoiceBoostState()
    
    for device in DEVICES:
        device_queues[device['name']] = Queue(maxsize=QUEUE_MAXSIZE)
        thread = threading.Thread(target=device_sender_thread, args=(device,))
        thread.daemon = True
        device_threads[device['name']] = thread
        thread.start()
        log_message(f"Started sender thread for {device['name']}")
    
    # Create windows for header and log
    header_height = len(DEVICES) + 5  # Title + separator + "Configured devices:" + devices + separator
    header_win = curses.newwin(header_height, curses.COLS, 0, 0)
    log_win = curses.newwin(curses.LINES - header_height, curses.COLS, header_height, 0)
    
    # Enable scrolling for log window
    log_win.scrollok(True)
    
    # Draw initial screen
    draw_screen(stdscr, header_win, log_win)
    
    log_message("Starting audio stream...")
    
    try:
        while True:
            audio_data = stream.read(CHUNK, exception_on_overflow=EXCEPTION_ON_OVERFLOW)
            filtered_audio_data, _metrics = process_audio_chunk(
                audio_data,
                sample_rate=RATE,
                volume_factor=VOLUME_FACTOR,
                muted=MUTED,
                voice_boost=VOICE_BOOST_ENABLED,
                voice_state=voice_state,
                crossover_enabled=CROSSOVER_ENABLED,
                crossover_freq=CROSSOVER_FREQ,
                filter_state=crossover_state,
            )
            send(filtered_audio_data)
            
            # Update the display
            draw_screen(stdscr, header_win, log_win)
            
            # Check for key presses
            try:
                key = stdscr.getch()
                if key == ord('q'):
                    raise KeyboardInterrupt
                elif key == 27:  # ESC key
                    log_message("Going back to device configuration...")
                    return True  # Return True to indicate we should go back to config
            except curses.error:
                pass

    except KeyboardInterrupt:
        log_message("Stopping audio stream...")

    finally:
        # Stop all sender threads
        stop_threads = True
        for device in list(DEVICES):
            q = device_queues.get(device['name'])
            if q is not None:
                try:
                    q.put(None, timeout=0.2)
                except Full:
                    pass

        for thread in list(device_threads.values()):
            thread.join(timeout=0.5)
            
        # Close audio resources
        if stream:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass
            stream = None
            
        # Close all sockets
        for sock in list(device_sockets.values()):
            try:
                sock.close()
            except OSError:
                pass
        device_sockets.clear()


def main(stdscr):
    while True:
        # Show device configuration UI first
        if configure_devices(stdscr):
            # If configuration successful and user wants to start streaming
            should_continue = send_audio(stdscr)
            if not should_continue:
                break
        else:
            break

if __name__ == '__main__':
    if curses is None:
        print("Error: 'curses' is not available on this platform. Use 'python web_sender.py' instead (or install windows-curses).")
        sys.exit(1)
    curses.wrapper(main)
