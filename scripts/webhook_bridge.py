import os
import json
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
import urllib.request

MQTT_HOST = os.environ.get("MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_PREFIX = "arlo"
CAMERA_NAME = "front_door"
MOTION_HOLD_SEC = 10.0

_motion_lock = threading.Lock()
_motion_timer = None
_motion_active = False


def mqtt_publish(topic: str, payload: str) -> None:
    """Zero-dependency MQTT 3.1.1 QoS-0 publish."""
    def enc_str(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("!H", len(b)) + b

    def enc_len(n: int) -> bytes:
        out = bytearray()
        while True:
            byte = n % 128
            n //= 128
            if n > 0:
                byte |= 0x80
            out.append(byte)
            if n == 0:
                break
        return bytes(out)

    client_id = f"arlo-hook-{int(time.time() * 1000) % 1000000}"
    var_hdr = b"\x00\x04MQTT\x04\x02\x00\x1e" + enc_str(client_id)
    connect_pkt = b"\x10" + enc_len(len(var_hdr)) + var_hdr

    pub_body = enc_str(topic) + payload.encode("utf-8")
    pub_pkt = b"\x30" + enc_len(len(pub_body)) + pub_body
    disc_pkt = b"\xe0\x00"

    with socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=3) as s:
        s.sendall(connect_pkt)
        s.recv(4)
        s.sendall(pub_pkt)
        s.sendall(disc_pkt)


def _clear_motion():
    global _motion_active, _motion_timer
    with _motion_lock:
        _motion_active = False
        _motion_timer = None
    try:
        mqtt_publish(f"{MQTT_PREFIX}/{CAMERA_NAME}/motion", "OFF")
        print(f"[{time.strftime('%H:%M:%S')}] -> Published MQTT motion OFF", flush=True)
    except Exception as e:
        print(f"  -> MQTT motion OFF failed: {e}", flush=True)


def trigger_motion():
    global _motion_active, _motion_timer
    with _motion_lock:
        if _motion_timer:
            _motion_timer.cancel()
        need_on = not _motion_active
        _motion_active = True
        _motion_timer = threading.Timer(MOTION_HOLD_SEC, _clear_motion)
        _motion_timer.daemon = True
        _motion_timer.start()
    if need_on:
        try:
            mqtt_publish(f"{MQTT_PREFIX}/{CAMERA_NAME}/motion", "ON")
            print(f"  -> Published MQTT motion ON to {MQTT_PREFIX}/{CAMERA_NAME}/motion", flush=True)
        except Exception as e:
            print(f"  -> MQTT motion ON failed: {e}", flush=True)



def trigger_twilio_ring():
    def _run():
        try:
            req = urllib.request.Request(os.environ.get("TWILIO_BRIDGE_URL", "http://127.0.0.1:15002") + "/internal/ring", data=b"{}", method="POST")
            with urllib.request.urlopen(req, timeout=8) as r:
                print(f"  -> Twilio ring trigger: {r.status} {r.read().decode('utf-8', 'replace')}", flush=True)
        except Exception as e:
            print(f"  -> Twilio ring trigger failed: {e}", flush=True)
    threading.Thread(target=_run, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def _handle(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        print(f"[{time.strftime('%H:%M:%S')}] {self.command} {self.path} body={raw[:250]}", flush=True)

        if self.path.startswith("/buttonPressed"):
            msg = json.dumps({"event": "ring", "ts": time.time()})
            try:
                mqtt_publish(f"{MQTT_PREFIX}/{CAMERA_NAME}/doorbell", msg)
                print(f"  -> Published MQTT doorbell ring to {MQTT_PREFIX}/{CAMERA_NAME}/doorbell", flush=True)
                trigger_twilio_ring()
            except Exception as e:
                print(f"  -> MQTT ring publish failed: {e}", flush=True)
        elif self.path.startswith("/motionDetected"):
            trigger_motion()

        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self):
        self._handle()

    def do_GET(self):
        self._handle()


if __name__ == "__main__":
    print("Starting Arlo webhook -> MQTT bridge (ring + motion) on :15001", flush=True)
    HTTPServer(("0.0.0.0", 15001), Handler).serve_forever()
