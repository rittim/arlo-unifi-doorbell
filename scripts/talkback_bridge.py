import os
import json
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

LISTEN_PORT = int(os.environ.get("TALKBACK_PORT", "7004"))
ARLO_IP = os.environ.get("ARLO_IP", "172.14.1.100")
ARLO_API_BASE = os.environ.get("ARLO_API_BASE", "http://127.0.0.1:15000")
ARLO_SERIAL = os.environ.get("ARLO_SERIAL", "YOUR_ARLO_SERIAL")
ARLO_DEFAULT_PORT = 5000
ARLO_STREAM_ID = 2
ARLO_PT = 97
IDLE_TIMEOUT = 1.5

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))


def arlo_send_msg(payload: dict) -> bool:
    url = f"{ARLO_API_BASE}/device/{ARLO_SERIAL}/message"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            res = resp.read().decode("utf-8", errors="replace").strip()
            mtype = payload.get("Type"); print(f"[talkback] arlo {mtype} -> {res}", flush=True)
            return True
    except Exception as e:
        mtype = payload.get("Type"); print(f"[talkback] arlo {mtype} error: {e}", flush=True)
        return False




def notify_protect_answered() -> None:
    def _run():
        try:
            req = urllib.request.Request(os.environ.get("TWILIO_BRIDGE_URL", "http://127.0.0.1:15002") + "/internal/protect-answered", data=b"{}", method="POST")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                print(f"[talkback] Notified twilio-bridge (Protect answered): {resp.read().decode('utf-8', 'replace')}", flush=True)
        except Exception as e:
            print(f"[talkback] protect-answered notify error: {e}", flush=True)
    threading.Thread(target=_run, daemon=True).start()

def is_phone_call_active() -> bool:
    try:
        with urllib.request.urlopen(os.environ.get("TWILIO_BRIDGE_URL", "http://127.0.0.1:15002") + "/api/config", timeout=0.5) as resp:
            return bool(json.loads(resp.read().decode("utf-8", "replace")).get("call_active"))
    except Exception:
        return False

def arlo_rtp_invite() -> int:
    arlo_send_msg({
        "Type": "rtpInvite",
        "ID": 59,
        "AudioStream": {
            "PayloadType": ARLO_PT,
            "PayloadTypeString": "OPUS",
            "Bitrate": 32000,
            "ID": ARLO_STREAM_ID,
        },
        "buttonPressed": False,
    })
    return ARLO_DEFAULT_PORT


def arlo_rtp_bye() -> None:
    arlo_send_msg({
        "Type": "rtpBye",
        "ID": 62,
        "Streams": [ARLO_STREAM_ID],
        "EndOfCall": False,
    })


def start_ffmpeg(mode: str, target_port: int):
    if mode == "adts":
        in_args = [
            "-fflags", "+nobuffer+discardcorrupt",
            "-flags", "low_delay",
            "-probesize", "32",
            "-analyzeduration", "0",
            "-f", "aac",
            "-i", "pipe:0",
        ]
    elif mode == "rtp_opus":
        in_args = [
            "-fflags", "+nobuffer",
            "-flags", "low_delay",
            "-probesize", "32",
            "-analyzeduration", "0",
            "-protocol_whitelist", "file,udp,rtp",
            "-i", "/tmp/tb.sdp",
        ]
    else:
        in_args = [
            "-fflags", "+nobuffer",
            "-flags", "low_delay",
            "-probesize", "32",
            "-analyzeduration", "0",
            "-i", "pipe:0",
        ]

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        *in_args,
        "-c:a", "libopus",
        "-ar", "48000",
        "-ac", "1",
        "-b:a", "32k",
        "-application", "voip",
        "-frame_duration", "20",
        "-payload_type", str(ARLO_PT),
        "-flush_packets", "1",
        "-f", "rtp", f"rtp://{ARLO_IP}:{target_port}",
    ]
    cmd_str = " ".join(cmd)
    print(f"[talkback] Starting ffmpeg ({mode}): {cmd_str}", flush=True)
    return subprocess.Popen(cmd, stdin=subprocess.PIPE)


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", LISTEN_PORT))
    sock.settimeout(0.5)
    print(
        f"[talkback] Listening for UniFi Protect talkback on UDP :{LISTEN_PORT} -> Arlo rtpInvite + Opus PT {ARLO_PT} ({ARLO_IP}:{ARLO_DEFAULT_PORT})",
        flush=True,
    )

    proc = None
    relay_sock = None
    mode = None
    last_pkt = 0.0
    pkt_count = 0
    total_bytes = 0
    min_len = 999999
    max_len = 0

    while True:
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            if proc and (time.time() - last_pkt) > IDLE_TIMEOUT:
                print(
                    f"[talkback] Session idle (pkts={pkt_count}, bytes={total_bytes}, len={min_len}..{max_len}), closing ffmpeg & sending rtpBye",
                    flush=True,
                )
                try:
                    if proc.stdin:
                        proc.stdin.close()
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    proc.kill()
                proc = None
                if relay_sock:
                    relay_sock.close()
                    relay_sock = None
                arlo_rtp_bye()
                mode = None
                pkt_count = 0
                total_bytes = 0
                min_len = 999999
                max_len = 0
            continue

        last_pkt = time.time()
        pkt_count += 1
        n = len(data)
        total_bytes += n
        if n < min_len:
            min_len = n
        if n > max_len:
            max_len = n

        if proc is None:
            if is_phone_call_active():
                continue
            hdr = data[:16].hex()
            print(f"[talkback] Incoming from {addr} len={n} hdr={hdr}", flush=True)
            notify_protect_answered()
            target_port = arlo_rtp_invite()
            if n >= 2 and data[0] == 0xFF and (data[1] & 0xF0) == 0xF0:
                mode = "adts"
                proc = start_ffmpeg(mode, target_port)
            elif n >= 12 and (data[0] & 0xC0) == 0x80:
                pt = data[1] & 0x7F
                print(f"[talkback] Detected RTP packet payload_type={pt}", flush=True)
                with open("/tmp/tb.sdp", "w") as f:
                    f.write(
                        "v=0\n"
                        "o=- 0 0 IN IP4 127.0.0.1\n"
                        "s=UniFiTalkback\n"
                        "c=IN IP4 127.0.0.1\n"
                        "t=0 0\n"
                        f"m=audio 17004 RTP/AVP {pt}\n"
                        f"a=rtpmap:{pt} opus/48000/2\n"
                    )
                mode = "rtp_opus"
                relay_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                proc = start_ffmpeg(mode, target_port)
            else:
                mode = "raw"
                proc = start_ffmpeg(mode, target_port)

        try:
            if mode == "rtp_opus" and relay_sock:
                relay_sock.sendto(data, ("127.0.0.1", 17004))
            elif proc and proc.stdin:
                proc.stdin.write(data)
                proc.stdin.flush()
        except BrokenPipeError:
            print("[talkback] ffmpeg pipe closed, resetting", flush=True)
            proc = None
            mode = None
            arlo_rtp_bye()


if __name__ == "__main__":
    main()
