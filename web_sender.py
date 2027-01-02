#!/usr/bin/env python3
"""
Web-based UI for SoundStream Audio Sender
Wraps sound_sender.py functionality with a Flask web interface
"""

from flask import Flask, jsonify, request, send_from_directory
from flask_socketio import SocketIO, emit
from flask_cors import CORS
from queue import Queue, Full
import os
import sys
import threading
import time
import webbrowser

# Import functions from sound_sender without running the main script
import sound_sender

try:
    import numpy as np
except ImportError:
    np = None

# Try to import noisereduce
try:
    import noisereduce as nr
    NOISE_REDUCE_AVAILABLE = True
except ImportError:
    NOISE_REDUCE_AVAILABLE = False
    print("Warning: noisereduce library not found. Noise reduction feature will be disabled.")

# Works both from the source tree and inside a PyInstaller bundle
BASE_DIR = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_DIR, 'static')

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path='')
app.config['SECRET_KEY'] = 'soundstream-secret-key'
CORS(app)

socketio = SocketIO(app, cors_allowed_origins="*", ping_timeout=60, ping_interval=25)

# Global state protected by stream_lock for start/stop transitions
stream_lock = threading.Lock()
streaming_active = False
streaming_thread = None
audio_stream = None
selected_device_index = None
noise_reduction_enabled = False
test_tone_channel = None
test_tone_until = 0.0
test_tone_start = 0.0
test_tone_phase = 0.0
crossover_state = sound_sender.CrossoverState()
voice_boost_state = sound_sender.VoiceBoostState()

# High-resolution backend spectrum analyzer (rolling 1024-sample window -> 72 log-spaced bins)
SPECTRUM_FFT_SIZE = 1024
SPECTRUM_BINS = 72
spectrum_buffer = np.zeros(SPECTRUM_FFT_SIZE, dtype=np.float32) if np is not None else None
spectrum_window = np.hanning(SPECTRUM_FFT_SIZE).astype(np.float32) if np is not None else None
_SPECTRUM_MIN_F = 50.0


def _compute_spectrum_bins(rate):
    if np is None or spectrum_buffer is None:
        return None
    max_f = max(1000.0, rate / 2.0)
    windowed = spectrum_buffer * spectrum_window
    mags = np.abs(np.fft.rfft(windowed)) * (2.0 / float(np.sum(spectrum_window)))
    freqs = np.fft.rfftfreq(SPECTRUM_FFT_SIZE, d=1.0 / float(rate))
    bin_positions = np.geomspace(_SPECTRUM_MIN_F, max_f, SPECTRUM_BINS)
    interp_mags = np.interp(bin_positions, freqs, mags)
    dbs = 20.0 * np.log10(np.maximum(interp_mags, 1e-4))
    norm = np.clip((dbs + 60.0) / 60.0, 0.0, 1.0)
    return [round(float(v), 4) for v in norm]

# Wrap log_message to emit logs to WebSocket
original_log_message = sound_sender.log_message


def web_log_message(msg):
    """Wrapper for log_message that also emits to WebSocket."""
    original_log_message(msg)
    socketio.emit('log_message', {'message': msg}, namespace='/logs')


sound_sender.log_message = web_log_message


def _firmware_crossover_supported():
    """True when a connected/configured vest reports firmware crossover support."""
    stats = sound_sender.get_device_stats(is_streaming=streaming_active)
    live_known = [st for st in stats.values() if st.get('firmware')]
    if live_known:
        return any(bool(st.get('crossover_supported')) for st in live_known)
    return any(bool(dev.get('crossover_supported')) for dev in sound_sender.DEVICES)


def _build_stream_status():
    return {
        'active': streaming_active,
        'devices_count': len(sound_sender.DEVICES),
        'noise_reduction': noise_reduction_enabled,
        'noise_reduction_available': NOISE_REDUCE_AVAILABLE,
        'volume_factor': sound_sender.VOLUME_FACTOR,
        'muted': sound_sender.MUTED,
        'voice_boost': sound_sender.VOICE_BOOST_ENABLED,
        'low_latency': sound_sender.LOW_LATENCY_MODE,
        'chest_gain': sound_sender.CHEST_GAIN,
        'shoulder_gain': sound_sender.SHOULDER_GAIN,
        'crossover_enabled': sound_sender.CROSSOVER_ENABLED,
        'crossover_freq': sound_sender.CROSSOVER_FREQ,
        'crossover_supported': _firmware_crossover_supported(),
        'last_audio_device_name': sound_sender.LAST_AUDIO_DEVICE_NAME,
        'selected_device_index': selected_device_index,
        'packet_bytes': sound_sender.PACKET_BYTES,
        'rate': sound_sender.RATE,
        'setup_completed': bool(sound_sender.config.get('ui', {}).get('setup_completed', False)),
    }


def _emit_stream_status():
    socketio.emit('stream_status', _build_stream_status(), namespace='/logs')


def _emit_devices_updated():
    socketio.emit('devices_updated', {'devices': sound_sender.DEVICES}, namespace='/logs')


def _emit_device_stats():
    socketio.emit(
        'device_stats',
        {'stats': sound_sender.get_device_stats(is_streaming=streaming_active)},
        namespace='/logs',
    )


def _unique_device_name(base_name, existing_names):
    """Return a unique device name by appending -2, -3, ... if needed."""
    name = base_name.strip() or "Vest"
    if name not in existing_names:
        return name
    suffix = 2
    while f"{name}-{suffix}" in existing_names:
        suffix += 1
    return f"{name}-{suffix}"


def _pick_best_audio_device(audio_devices):
    """Select the best default audio input device automatically.

    Priority:
      1. Previously saved last_audio_device_name (exact match)
      2. Matches configured audio_source ('blackhole' -> virtual, 'microphone' -> physical)
      3. First available input device
    """
    if not audio_devices:
        return None

    saved_name = (sound_sender.LAST_AUDIO_DEVICE_NAME or '').strip()
    if saved_name:
        for dev in audio_devices:
            if dev['name'] == saved_name:
                return dev

    prefer_virtual = sound_sender.AUDIO_SOURCE == 'blackhole'
    for dev in audio_devices:
        if bool(dev.get('is_virtual')) == prefer_virtual:
            return dev

    return audio_devices[0]


def _add_single_device(raw_device):
    """Validate and append one device. Returns (clean_device, error_msg)."""
    clean, err = sound_sender.validate_device(raw_device)
    if err:
        return None, err

    for existing in sound_sender.DEVICES:
        if existing['ip'] == clean['ip'] and existing['port'] == clean['port']:
            return None, 'Device already exists'
        if existing['name'] == clean['name']:
            return None, f"Device name '{clean['name']}' is already in use"

    sound_sender.DEVICES.append(clean)
    sound_sender.config['devices'] = sound_sender.DEVICES
    return clean, None


def _start_sender_thread_for_device(device):
    name = device['name']
    sound_sender.device_queues[name] = Queue(maxsize=sound_sender.QUEUE_MAXSIZE)
    thread = threading.Thread(target=sound_sender.device_sender_thread, args=(device,), daemon=True)
    sound_sender.device_threads[name] = thread
    thread.start()
    web_log_message(f"Started sender thread for {name}")


def _cleanup_streaming_resources(wait_thread=True):
    """Stop sender threads, audio stream, and sockets safely."""
    global audio_stream, streaming_thread

    sound_sender.stop_threads = True
    sound_sender.reset_send_buffer()
    for name, q in list(sound_sender.device_queues.items()):
        try:
            q.put(None, timeout=0.1)
        except Full:
            pass

    if wait_thread and streaming_thread is not None and streaming_thread is not threading.current_thread():
        streaming_thread.join(timeout=1.5)
    streaming_thread = None

    for thread in list(sound_sender.device_threads.values()):
        thread.join(timeout=0.5)
    sound_sender.device_threads.clear()
    sound_sender.device_queues.clear()

    if audio_stream is not None:
        try:
            audio_stream.stop_stream()
            audio_stream.close()
        except Exception:
            pass
        audio_stream = None

    for sock in list(sound_sender.device_sockets.values()):
        try:
            sock.close()
        except OSError:
            pass
    sound_sender.device_sockets.clear()


@app.route('/')
def index():
    """Serve the main web interface"""
    return send_from_directory(STATIC_DIR, 'index.html')


@app.route('/api/health')
def health():
    """Simple readiness probe for the desktop wrapper."""
    return jsonify({'status': 'ok', 'version': '0.2'})


@app.route('/api/config', methods=['GET'])
def get_config():
    """Get current configuration"""
    return jsonify(sound_sender.config)


@app.route('/api/config', methods=['PUT'])
def update_config():
    """Deep-merge and validate configuration update."""
    new_config = request.json
    if not isinstance(new_config, dict):
        return jsonify({'success': False, 'error': 'Invalid configuration payload'}), 400

    # If devices list is provided, validate every entry
    if 'devices' in new_config:
        if not isinstance(new_config['devices'], list):
            return jsonify({'success': False, 'error': 'devices must be a list'}), 400
        cleaned_devices = []
        seen_endpoints = set()
        seen_names = set()
        for raw in new_config['devices']:
            clean, err = sound_sender.validate_device(raw)
            if err:
                return jsonify({'success': False, 'error': err}), 400
            key = f"{clean['ip']}:{clean['port']}"
            if key in seen_endpoints:
                return jsonify({'success': False, 'error': f"Duplicate device address: {key}"}), 400
            if clean['name'] in seen_names:
                return jsonify({'success': False, 'error': f"Duplicate device name: {clean['name']}"}), 400
            seen_endpoints.add(key)
            seen_names.add(clean['name'])
            cleaned_devices.append(clean)
        new_config = dict(new_config)
        new_config['devices'] = cleaned_devices

    try:
        merged = sound_sender.sanitize_config(
            sound_sender.deep_merge_config(sound_sender.config, new_config)
        )
    except (TypeError, ValueError) as e:
        return jsonify({'success': False, 'error': f'Invalid configuration value: {e}'}), 400

    if not sound_sender.save_config(merged):
        return jsonify({'success': False, 'error': 'Failed to save configuration'}), 500

    sound_sender.config.clear()
    sound_sender.config.update(merged)
    sound_sender.sync_globals_from_config()

    _emit_devices_updated()
    _emit_stream_status()
    socketio.emit('config_updated', {'config': sound_sender.config}, namespace='/logs')
    return jsonify({'success': True, 'config': sound_sender.config})


@app.route('/api/devices', methods=['GET'])
def get_devices():
    """Get list of configured devices"""
    return jsonify(sound_sender.DEVICES)


@app.route('/api/devices/stats', methods=['GET'])
def get_devices_stats():
    """Get live structured metrics for configured devices."""
    return jsonify({
        'active': streaming_active,
        'stats': sound_sender.get_device_stats(is_streaming=streaming_active),
    })


@app.route('/api/devices', methods=['POST'])
def add_device():
    """Add a new device"""
    clean, err = _add_single_device(request.json)
    if err:
        return jsonify({'success': False, 'error': err}), 400

    if sound_sender.save_config(sound_sender.config):
        if streaming_active:
            _start_sender_thread_for_device(clean)
        _emit_devices_updated()
        _emit_device_stats()
        return jsonify({'success': True, 'devices': sound_sender.DEVICES})

    # Rollback on save error
    sound_sender.DEVICES.pop()
    return jsonify({'success': False, 'error': 'Failed to save configuration'}), 500


@app.route('/api/devices/batch', methods=['POST'])
def add_devices_batch():
    """Add multiple discovered devices at once, skipping already-registered addresses."""
    payload = request.json or {}
    raw_list = payload.get('devices', [])
    if not isinstance(raw_list, list):
        return jsonify({'success': False, 'error': 'devices must be a list'}), 400

    existing_endpoints = {f"{d['ip']}:{d['port']}" for d in sound_sender.DEVICES}
    existing_names = {d['name'] for d in sound_sender.DEVICES}
    added = []
    skipped = 0

    for raw in raw_list:
        clean, err = sound_sender.validate_device(raw)
        if err:
            skipped += 1
            continue
        key = f"{clean['ip']}:{clean['port']}"
        if key in existing_endpoints:
            skipped += 1
            continue
        clean['name'] = _unique_device_name(clean['name'], existing_names)
        sound_sender.DEVICES.append(clean)
        existing_endpoints.add(key)
        existing_names.add(clean['name'])
        added.append(clean)

    if added:
        sound_sender.config['devices'] = sound_sender.DEVICES
        if not sound_sender.save_config(sound_sender.config):
            return jsonify({'success': False, 'error': 'Failed to save configuration'}), 500
        if streaming_active:
            for dev in added:
                _start_sender_thread_for_device(dev)
        _emit_devices_updated()
        _emit_device_stats()

    return jsonify({
        'success': True,
        'added': added,
        'skipped': skipped,
        'devices': sound_sender.DEVICES,
    })


@app.route('/api/devices/<int:index>', methods=['PUT'])
def update_device(index):
    """Update an existing device"""
    if index < 0 or index >= len(sound_sender.DEVICES):
        return jsonify({'success': False, 'error': 'Device not found'}), 404

    device_data = request.json or {}
    current = sound_sender.DEVICES[index]
    merged = {
        'name': device_data.get('name', current['name']),
        'ip': device_data.get('ip', current['ip']),
        'port': device_data.get('port', current['port']),
        'volume': device_data.get('volume', current.get('volume', 1.0)),
    }
    clean, err = sound_sender.validate_device(merged)
    if err:
        return jsonify({'success': False, 'error': err}), 400
    # Preserve discovery firmware metadata only when the endpoint is unchanged
    if clean['ip'] == current['ip'] and int(clean['port']) == int(current['port']):
        for key in ('firmware', 'firmware_version', 'capabilities', 'crossover_supported'):
            if key in current:
                clean[key] = current[key]

    for i, existing in enumerate(sound_sender.DEVICES):
        if i == index:
            continue
        if existing['ip'] == clean['ip'] and existing['port'] == clean['port']:
            return jsonify({'success': False, 'error': 'Device address already exists'}), 400
        if existing['name'] == clean['name']:
            return jsonify({'success': False, 'error': f"Device name '{clean['name']}' is already in use"}), 400

    current.clear()
    current.update(clean)
    sound_sender.config['devices'] = sound_sender.DEVICES

    if sound_sender.save_config(sound_sender.config):
        _emit_devices_updated()
        _emit_device_stats()
        return jsonify({'success': True, 'devices': sound_sender.DEVICES})
    return jsonify({'success': False, 'error': 'Failed to save configuration'}), 500


@app.route('/api/devices/<int:index>', methods=['DELETE'])
def delete_device(index):
    """Delete a device"""
    if index < 0 or index >= len(sound_sender.DEVICES):
        return jsonify({'success': False, 'error': 'Device not found'}), 404

    removed = sound_sender.DEVICES.pop(index)
    sound_sender.config['devices'] = sound_sender.DEVICES

    q = sound_sender.device_queues.pop(removed['name'], None)
    if q is not None:
        try:
            q.put(None, timeout=0.1)
        except Full:
            pass
    sound_sender.device_threads.pop(removed['name'], None)

    if sound_sender.save_config(sound_sender.config):
        _emit_devices_updated()
        _emit_device_stats()
        return jsonify({'success': True, 'devices': sound_sender.DEVICES})
    return jsonify({'success': False, 'error': 'Failed to save configuration'}), 500


@app.route('/api/devices/scan', methods=['POST'])
def scan_devices():
    """Scan for devices on the network"""
    discovered = sound_sender.discover_devices()
    return jsonify({'success': True, 'devices': discovered})


@app.route('/api/audio-devices', methods=['GET'])
def get_audio_devices():
    """Get list of available audio input devices plus recommended default."""
    try:
        devices = sound_sender.list_audio_devices()
    except Exception as e:
        return jsonify({'success': False, 'error': str(e), 'devices': []}), 500
    return jsonify(devices)


@app.route('/api/auto-setup', methods=['POST'])
def auto_setup():
    """One-click zero-config setup for non-technical users.

    1. Scans LAN for SoundStream vests and auto-adds any new devices.
    2. Selects the best audio input device automatically and saves it.
    """
    discovered = sound_sender.discover_devices()
    existing_endpoints = {f"{d['ip']}:{d['port']}" for d in sound_sender.DEVICES}
    existing_names = {d['name'] for d in sound_sender.DEVICES}
    added = []

    for raw in discovered:
        clean, err = sound_sender.validate_device(raw)
        if err:
            continue
        key = f"{clean['ip']}:{clean['port']}"
        if key in existing_endpoints:
            for existing in sound_sender.DEVICES:
                if f"{existing['ip']}:{existing['port']}" == key:
                    for meta_key in ('firmware', 'firmware_version', 'capabilities', 'crossover_supported'):
                        if meta_key in clean:
                            existing[meta_key] = clean[meta_key]
                    break
            continue
        clean['name'] = _unique_device_name(clean['name'], existing_names)
        sound_sender.DEVICES.append(clean)
        existing_endpoints.add(key)
        existing_names.add(clean['name'])
        added.append(clean)

    audio_device = None
    audio_error = None
    try:
        audio_devices = sound_sender.list_audio_devices()
        audio_device = _pick_best_audio_device(audio_devices)
        if audio_device is not None:
            sound_sender.config['audio']['last_audio_device_name'] = audio_device['name']
            sound_sender.LAST_AUDIO_DEVICE_NAME = audio_device['name']
    except Exception as e:
        audio_error = str(e)

    sound_sender.config['devices'] = sound_sender.DEVICES
    sound_sender.save_config(sound_sender.config)

    if streaming_active and added:
        for dev in added:
            _start_sender_thread_for_device(dev)

    _emit_devices_updated()
    _emit_device_stats()
    _emit_stream_status()

    summary = f"Auto-setup found {len(discovered)} device(s), added {len(added)} new."
    if audio_device:
        summary += f" Input set to '{audio_device['name']}'."
    web_log_message(summary)

    return jsonify({
        'success': True,
        'discovered_count': len(discovered),
        'added': added,
        'devices': sound_sender.DEVICES,
        'audio_device': audio_device,
        'audio_error': audio_error,
        'message': summary,
    })


@app.route('/api/setup/complete', methods=['POST'])
def complete_setup():
    """Mark initial onboarding setup as completed so future visits open Console directly."""
    data = request.json or {}
    completed = bool(data.get('completed', True))
    sound_sender.config.setdefault('ui', {})['setup_completed'] = completed
    sound_sender.save_config(sound_sender.config)
    _emit_stream_status()
    return jsonify({'success': True, 'setup_completed': completed})


@app.route('/api/audio/volume', methods=['POST'])
def set_volume():
    """Update volume factor and/or mute state in real time without restarting."""
    data = request.json or {}
    changed = False

    if 'volume_factor' in data:
        try:
            vol = float(data['volume_factor'])
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Invalid volume value'}), 400
        vol = max(0.0, min(sound_sender.MAX_VOLUME_FACTOR, vol))
        sound_sender.VOLUME_FACTOR = vol
        sound_sender.config['audio']['volume_factor'] = vol
        changed = True

    if 'muted' in data:
        muted = bool(data['muted'])
        sound_sender.MUTED = muted
        sound_sender.config['audio']['muted'] = muted
        changed = True

    if 'voice_boost' in data:
        enabled = bool(data['voice_boost'])
        sound_sender.VOICE_BOOST_ENABLED = enabled
        sound_sender.config['audio']['voice_boost'] = enabled
        voice_boost_state.reset()
        changed = True

    if 'low_latency' in data:
        enabled = bool(data['low_latency'])
        sound_sender.LOW_LATENCY_MODE = enabled
        sound_sender.config['audio']['low_latency'] = enabled
        web_log_message(f"Latency mode: {'low latency' if enabled else 'stable'} (applies on next start)")
        changed = True

    if changed:
        sound_sender.save_config(sound_sender.config)
        _emit_stream_status()

    return jsonify({
        'success': True,
        'volume_factor': sound_sender.VOLUME_FACTOR,
        'muted': sound_sender.MUTED,
        'voice_boost': sound_sender.VOICE_BOOST_ENABLED,
        'low_latency': sound_sender.LOW_LATENCY_MODE,
    })


@app.route('/api/audio/crossover', methods=['POST'])
def set_crossover():
    """Crossover enable/frequency and chest/shoulder gain control (V2 hardware)."""
    data = request.json or {}
    changed_control = False

    if 'enabled' in data:
        enabled = bool(data['enabled'])
        if enabled and not _firmware_crossover_supported():
            return jsonify({
                'success': False,
                'error': '当前背心版本不支持双频分频，请连接三路分频版背心',
                'crossover_supported': False,
            }), 400
        sound_sender.CROSSOVER_ENABLED = enabled
        sound_sender.config['audio']['crossover_enabled'] = enabled
        if not enabled:
            crossover_state.reset()
        changed_control = True
        web_log_message(f"Dual-channel crossover {'enabled' if enabled else 'disabled'}")

    if 'freq' in data:
        try:
            freq = int(float(data['freq']))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Invalid crossover frequency'}), 400
        max_freq = max(100, sound_sender.RATE // 2 - 100)
        freq = max(60, min(max_freq, freq))
        sound_sender.CROSSOVER_FREQ = freq
        sound_sender.config['audio']['crossover_freq'] = freq
        changed_control = True

    if 'chest_gain' in data or 'shoulder_gain' in data:
        try:
            if 'chest_gain' in data:
                cg = float(data['chest_gain'])
                sound_sender.CHEST_GAIN = max(0.0, min(3.0, cg))
                sound_sender.config['audio']['chest_gain'] = sound_sender.CHEST_GAIN
            if 'shoulder_gain' in data:
                sg = float(data['shoulder_gain'])
                sound_sender.SHOULDER_GAIN = max(0.0, min(3.0, sg))
                sound_sender.config['audio']['shoulder_gain'] = sound_sender.SHOULDER_GAIN
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Invalid gain value'}), 400
        changed_control = True

    if changed_control:
        for dev in list(sound_sender.DEVICES):
            sound_sender.send_device_crossover_control(dev, sound_sender.CROSSOVER_ENABLED)

    sound_sender.save_config(sound_sender.config)
    _emit_stream_status()
    return jsonify({
        'success': True,
        'crossover_enabled': sound_sender.CROSSOVER_ENABLED,
        'crossover_freq': sound_sender.CROSSOVER_FREQ,
        'chest_gain': sound_sender.CHEST_GAIN,
        'shoulder_gain': sound_sender.SHOULDER_GAIN,
        'crossover_supported': _firmware_crossover_supported(),
    })


@app.route('/api/audio/test', methods=['POST'])
def play_test_tone():
    """Inject a short hardware-test tone into the running stream."""
    global test_tone_channel, test_tone_until, test_tone_start, test_tone_phase
    if not streaming_active:
        return jsonify({'success': False, 'error': '请先开始串流再测试'}), 400
    data = request.json or {}
    channel = str(data.get('channel', 'chest')).lower()
    if channel not in ('chest', 'left', 'right'):
        return jsonify({'success': False, 'error': 'Invalid test channel'}), 400
    test_tone_channel = channel
    test_tone_start = time.time()
    test_tone_until = test_tone_start + 1.5
    test_tone_phase = 0.0
    web_log_message(f"Hardware test tone: {channel}")
    return jsonify({'success': True, 'channel': channel, 'duration': 1.5})


@app.route('/api/stream/start', methods=['POST'])
def start_streaming():
    """Start audio streaming (auto-selects best audio device if omitted)."""
    global streaming_active, streaming_thread, audio_stream, selected_device_index

    with stream_lock:
        if streaming_active:
            return jsonify({'success': False, 'error': 'Streaming already active'}), 400

        if not sound_sender.DEVICES:
            return jsonify({'success': False, 'error': 'No devices found. Click Auto-Setup or Add a device first.'}), 400

        data = request.json or {}
        raw_index = data.get('device_index')

        try:
            audio_devices = sound_sender.list_audio_devices()
        except Exception as e:
            web_log_message(f"Error listing audio devices: {e}")
            return jsonify({'success': False, 'error': f'Audio subsystem error: {e}'}), 500

        chosen_device = None
        if raw_index is not None and raw_index != '':
            try:
                device_index = int(raw_index)
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'Invalid audio device index'}), 400
            for dev in audio_devices:
                if dev['index'] == device_index:
                    chosen_device = dev
                    break
            if chosen_device is None:
                return jsonify({'success': False, 'error': 'Selected audio device is no longer available'}), 400
        else:
            chosen_device = _pick_best_audio_device(audio_devices)
            if chosen_device is None:
                return jsonify({'success': False, 'error': 'No audio input device available'}), 400

        device_index = chosen_device['index']

        try:
            _cleanup_streaming_resources(wait_thread=False)

            selected_device_index = device_index
            sound_sender.LAST_AUDIO_DEVICE_NAME = chosen_device['name']
            sound_sender.config['audio']['last_audio_device_name'] = chosen_device['name']
            sound_sender.save_config(sound_sender.config)

            audio_stream = sound_sender.open_audio_input_stream(
                chosen_device,
                sound_sender.RATE,
                sound_sender.CHUNK,
                sound_sender.CHANNELS,
                sound_sender.FORMAT,
            )

            sound_sender.stop_threads = False
            sound_sender.device_queues.clear()
            sound_sender.device_threads.clear()
            sound_sender.reset_send_buffer()
            sound_sender.reset_device_stats()
            crossover_state.reset()
            voice_boost_state.reset()

            for device in list(sound_sender.DEVICES):
                _start_sender_thread_for_device(device)

            streaming_active = True
            streaming_thread = threading.Thread(target=audio_streaming_worker, daemon=True)
            streaming_thread.start()

            web_log_message(
                f"Audio streaming started (input='{chosen_device['name']}', "
                f"rate={sound_sender.RATE}Hz, packet={sound_sender.PACKET_BYTES}B)"
            )
            _emit_stream_status()
            _emit_device_stats()
            return jsonify({
                'success': True,
                'message': 'Streaming started',
                'audio_device': chosen_device,
                'status': _build_stream_status(),
            })

        except Exception as e:
            streaming_active = False
            _cleanup_streaming_resources(wait_thread=False)
            web_log_message(f"Error starting stream: {e}")
            _emit_stream_status()
            return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/stream/stop', methods=['POST'])
def stop_streaming():
    """Stop audio streaming"""
    global streaming_active

    with stream_lock:
        if not streaming_active:
            return jsonify({'success': False, 'error': 'Streaming not active'}), 400

        try:
            streaming_active = False
            _cleanup_streaming_resources(wait_thread=True)
            web_log_message("Audio streaming stopped")
            _emit_stream_status()
            _emit_device_stats()
            return jsonify({'success': True, 'message': 'Streaming stopped'})
        except Exception as e:
            web_log_message(f"Error stopping stream: {e}")
            return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/stream/status', methods=['GET'])
def get_stream_status():
    """Get current streaming status"""
    return jsonify(_build_stream_status())


@app.route('/api/logs', methods=['GET'])
def get_logs():
    """Get current logs"""
    with sound_sender.log_lock:
        logs = list(sound_sender.log_messages)
    return jsonify(logs)


@app.route('/api/noise-reduction', methods=['POST'])
def toggle_noise_reduction():
    """Toggle noise reduction"""
    global noise_reduction_enabled

    if not NOISE_REDUCE_AVAILABLE:
        return jsonify({'success': False, 'error': 'Noise reduction library not available'}), 400

    data = request.json or {}
    noise_reduction_enabled = bool(data.get('enabled', False))

    web_log_message(f"Noise reduction {'enabled' if noise_reduction_enabled else 'disabled'}")
    _emit_stream_status()
    return jsonify({'success': True, 'enabled': noise_reduction_enabled})


def audio_streaming_worker():
    """Worker thread for audio capture, processing, visualization, and UDP fan-out."""
    global streaming_active, test_tone_channel, test_tone_phase

    last_level_emit = time.time()
    last_stats_emit = time.time()
    consecutive_read_errors = 0
    if spectrum_buffer is not None:
        spectrum_buffer.fill(0.0)

    try:
        while streaming_active:
            stream_ref = audio_stream
            if stream_ref is None:
                break

            try:
                if hasattr(stream_ref, 'read_available'):
                    audio_data = stream_ref.read_available()
                    consecutive_read_errors = 0
                    if not audio_data:
                        time.sleep(0.001)
                        continue
                else:
                    audio_data = stream_ref.read(
                        sound_sender.CHUNK,
                        exception_on_overflow=False,
                    )
                    consecutive_read_errors = 0
            except Exception as e:
                consecutive_read_errors += 1
                if consecutive_read_errors == 1:
                    web_log_message(f"Audio read warning: {e}")
                if consecutive_read_errors >= 25:
                    web_log_message("Audio input disconnected or failed repeatedly. Stopping stream.")
                    break
                time.sleep(0.02)
                continue

            # Hardware test tone injection (chest 80 Hz, shoulders 1000 Hz L/R).
            if test_tone_channel and time.time() < test_tone_until and np is not None:
                frames = max(1, len(audio_data) // 4)
                freq = 80.0 if test_tone_channel == 'chest' else 1000.0
                t = test_tone_phase + (2.0 * np.pi * freq) * np.arange(frames, dtype=np.float64) / max(1, sound_sender.RATE)
                wave = (np.sin(t) * 9000.0).astype(np.int16)
                stereo = np.zeros((frames, 2), dtype=np.int16)
                if test_tone_channel == 'chest':
                    stereo[:, 0] = wave
                    stereo[:, 1] = wave
                elif test_tone_channel == 'left':
                    stereo[:, 0] = wave
                else:
                    stereo[:, 1] = wave
                test_tone_phase = (test_tone_phase + 2.0 * np.pi * freq * frames / max(1, sound_sender.RATE)) % (2.0 * np.pi)
                sound_sender.send(stereo.tobytes())
                now_t = time.time()
                if now_t - last_level_emit >= 0.033:
                    out_arr = stereo[:, 0].astype(np.float32)
                    rms_val = float(np.sqrt(np.mean(out_arr ** 2)) / 32768.0)
                    metrics = {
                        'rms': rms_val, 'peak': rms_val, 'out_rms': rms_val, 'out_peak': rms_val,
                        'low_rms': rms_val, 'high_rms': rms_val, 'crossover': bool(sound_sender.CROSSOVER_ENABLED),
                        'values': [int(v) for v in wave[::max(1, frames // 128)][:128]],
                    }
                    socketio.emit('audio_level', metrics, namespace='/logs')
                    last_level_emit = now_t
                continue
            if test_tone_channel and time.time() >= test_tone_until:
                test_tone_channel = None

            if noise_reduction_enabled and NOISE_REDUCE_AVAILABLE and np is not None:
                try:
                    raw_arr = np.frombuffer(audio_data, dtype=np.int16)
                    reduced = nr.reduce_noise(
                        y=raw_arr.astype(np.float32),
                        sr=sound_sender.RATE,
                        stationary=True,
                        prop_decrease=0.75,
                        n_fft=512,
                    )
                    audio_data = np.clip(reduced, -32768.0, 32767.0).astype(np.int16).tobytes()
                except Exception:
                    pass

            # 3-amplifier firmware performs crossover in hardware; send it full-band
            # and let the firmware split chest/shoulders. Legacy firmware keeps the
            # PC-side L/R crossover path.
            live_stats = sound_sender.get_device_stats(is_streaming=True)
            fw_crossover_active = any(bool(st.get('crossover_supported')) for st in live_stats.values())
            sender_crossover = bool(sound_sender.CROSSOVER_ENABLED and not fw_crossover_active)

            stereo_bytes, metrics = sound_sender.process_audio_chunk(
                audio_data,
                sample_rate=sound_sender.RATE,
                volume_factor=sound_sender.VOLUME_FACTOR,
                muted=sound_sender.MUTED,
                voice_boost=sound_sender.VOICE_BOOST_ENABLED,
                voice_state=voice_boost_state,
                crossover_enabled=sender_crossover,
                crossover_freq=sound_sender.CROSSOVER_FREQ,
                filter_state=crossover_state,
            )
            if fw_crossover_active and sound_sender.CROSSOVER_ENABLED:
                metrics['crossover'] = True

            sound_sender.send(stereo_bytes)

            if spectrum_buffer is not None and np is not None:
                pcm = np.frombuffer(audio_data, dtype=np.int16).astype(np.float32) / 32768.0
                if pcm.size > 0:
                    take = min(pcm.size, SPECTRUM_FFT_SIZE)
                    if take < SPECTRUM_FFT_SIZE:
                        spectrum_buffer[:-take] = spectrum_buffer[take:]
                        spectrum_buffer[-take:] = pcm[-take:]
                    else:
                        spectrum_buffer[:] = pcm[-SPECTRUM_FFT_SIZE:]

            now = time.time()
            if now - last_level_emit >= 0.033:  # ~30 fps for smoother spectrum
                if np is not None and spectrum_buffer is not None:
                    metrics['spectrum'] = _compute_spectrum_bins(sound_sender.RATE)
                socketio.emit('audio_level', metrics, namespace='/logs')
                last_level_emit = now

            if now - last_stats_emit >= 0.5:  # 2 Hz structured device telemetry
                _emit_device_stats()
                last_stats_emit = now

    except Exception as e:
        web_log_message(f"Streaming error: {e}")
    finally:
        if streaming_active:
            with stream_lock:
                streaming_active = False
                _cleanup_streaming_resources(wait_thread=False)
            _emit_stream_status()
            _emit_device_stats()


@socketio.on('connect', namespace='/logs')
def handle_connect():
    """Handle WebSocket connection and push current state immediately."""
    print('Client connected to logs')
    emit('stream_status', _build_stream_status())
    emit('devices_updated', {'devices': sound_sender.DEVICES})
    emit('device_stats', {'stats': sound_sender.get_device_stats(is_streaming=streaming_active)})
    with sound_sender.log_lock:
        logs = list(sound_sender.log_messages)
    for log in logs[-50:]:
        emit('log_message', {'message': log})


@socketio.on('disconnect', namespace='/logs')
def handle_disconnect():
    """Handle WebSocket disconnection"""
    print('Client disconnected from logs')


if __name__ == '__main__':
    host = os.environ.get('SOUNDSTREAM_HOST', '0.0.0.0')
    port = int(os.environ.get('SOUNDSTREAM_PORT', '6001'))
    url = f"http://localhost:{port}" if host == '0.0.0.0' else f"http://{host}:{port}"
    print("=" * 80)
    print("SoundStream Web Interface")
    print("=" * 80)
    print(f"Open your browser to: {url}")
    print("Press Ctrl+C to stop the server")
    print("=" * 80)
    print("\nTip: Click 'Auto-Setup' in the web UI to discover vests and pick your audio source automatically.\n")

    # Desktop app (Electron) sets SOUNDSTREAM_NO_BROWSER=1 and opens its own window.
    if os.environ.get('SOUNDSTREAM_NO_BROWSER') != '1':
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    socketio.run(app, host=host, port=port, debug=False, allow_unsafe_werkzeug=True)
