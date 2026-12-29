import argparse
import socket
import time
import threading

# CONFIGURATION (Match these to your receiver_config.h)

DISCOVERY_PORT = 6667  # Change this to your DISCOVERY_PORT
AUDIO_PORT = 6666      # Change this to your PORT
DEVICE_NAME = "Vest-Parody"
BROADCAST_INTERVAL = 5  # Seconds


# Attempt to get the computer's local IP address
def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Doesn't even have to be reachable
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip


LOCAL_IP = get_local_ip()


def get_discovery_message(name=DEVICE_NAME, ip=LOCAL_IP, audio_port=AUDIO_PORT):
    """Formats the message: SOUNDSTREAM_DISCOVERY|NAME|IP|PORT"""
    return f"SOUNDSTREAM_DISCOVERY|{name}|{ip}|{audio_port}"


def periodic_broadcast(stop_event=None):
    """Sends a UDP broadcast heartbeat every X seconds."""
    print(f"[*] Starting periodic broadcast on port {DISCOVERY_PORT}...")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

        while not (stop_event and stop_event.is_set()):
            message = get_discovery_message()
            try:
                sock.sendto(message.encode(), ('<broadcast>', DISCOVERY_PORT))
                print(f"[Broadcast] Sent: {message}")
            except OSError as e:
                print(f"[Broadcast] Send failed: {e}")
            if stop_event:
                stop_event.wait(BROADCAST_INTERVAL)
            else:
                time.sleep(BROADCAST_INTERVAL)


def listen_for_requests(stop_event=None):
    """Listens for 'SOUNDSTREAM_DISCOVERY_REQUEST' and replies directly."""
    print(f"[*] Listening for discovery requests on port {DISCOVERY_PORT}...")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        # Allow multiple apps to use the same port and bind to all interfaces
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.5)
        sock.bind(('', DISCOVERY_PORT))

        while not (stop_event and stop_event.is_set()):
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError as e:
                print(f"[Discovery] Socket error: {e}")
                continue

            message = data.decode('utf-8', errors='ignore').strip()
            if message.startswith("SOUNDSTREAM_DISCOVERY_REQUEST"):
                print(f"[Request] Received request from {addr}")
                response = get_discovery_message()
                try:
                    sock.sendto(response.encode(), addr)
                    print(f"[Response] Sent info to {addr}")
                except OSError as e:
                    print(f"[Response] Failed to send to {addr}: {e}")


def listen_for_audio(audio_port=AUDIO_PORT, ack_enabled=True, stop_event=None):
    """Optional mock ESP32 audio receiver that replies with 'OK' ACKs."""
    print(f"[*] Listening for UDP audio on port {audio_port} (ACK={'ON' if ack_enabled else 'OFF'})...")
    packets = 0
    bytes_total = 0
    last_report = time.time()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.settimeout(0.5)
        sock.bind(('', audio_port))

        while not (stop_event and stop_event.is_set()):
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError as e:
                print(f"[Audio] Socket error: {e}")
                continue

            packets += 1
            bytes_total += len(data)
            if ack_enabled:
                try:
                    sock.sendto(b"OK", addr)
                except OSError:
                    pass

            now = time.time()
            if now - last_report >= 2.0:
                print(f"[Audio] Received {packets} packets ({bytes_total} bytes), last={len(data)}B from {addr[0]}")
                last_report = now


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SoundStream ESP32 Device Emulator")
    parser.add_argument("--name", default=DEVICE_NAME, help="Emulated device name")
    parser.add_argument("--audio-port", type=int, default=AUDIO_PORT, help="UDP audio port")
    parser.add_argument("--discovery-port", type=int, default=DISCOVERY_PORT, help="UDP discovery port")
    parser.add_argument("--with-audio", action="store_true", help="Also receive audio packets and reply with OK ACKs")
    args = parser.parse_args()

    DEVICE_NAME = args.name
    AUDIO_PORT = args.audio_port
    DISCOVERY_PORT = args.discovery_port

    print("--- SoundStream Discovery Emulator ---")
    print(f"Emulating: {DEVICE_NAME} at {LOCAL_IP} (audio:{AUDIO_PORT}, discovery:{DISCOVERY_PORT})")

    stop = threading.Event()
    threads = [
        threading.Thread(target=periodic_broadcast, args=(stop,), daemon=True),
        threading.Thread(target=listen_for_requests, args=(stop,), daemon=True),
    ]
    if args.with_audio:
        threads.append(threading.Thread(target=listen_for_audio, args=(AUDIO_PORT, True, stop), daemon=True))

    for t in threads:
        t.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        stop.set()
        print("\nStopping emulator...")