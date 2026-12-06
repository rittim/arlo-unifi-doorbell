import asyncio
import audioop
import base64
import hashlib
import hmac
import io
import wave
import json
import os
import re
import secrets
import time
from collections import deque
from xml.sax.saxutils import escape

import aiohttp
from aiohttp import web

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("TWILIO_BRIDGE_PORT", "15002"))
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://your-host.tailnet.ts.net:8443").rstrip("/")
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
TWILIO_FROM_NUMBER = os.environ.get("TWILIO_FROM_NUMBER", "").strip()
STREAM_SECRET = os.environ.get("STREAM_SECRET", "") or secrets.token_hex(24)
CONFIG_PATH = os.environ.get("DOORBELL_CONFIG_PATH", "/app/doorbell_phone_config.json")
AWAY_WAV_PATH = os.environ.get("AWAY_WAV_PATH", "/app/away_message.wav")

ARLO_IP = os.environ.get("ARLO_IP", "172.14.1.100")
ARLO_API_BASE = os.environ.get("ARLO_API_BASE", "http://127.0.0.1:15000")
ARLO_SERIAL = os.environ.get("ARLO_SERIAL", "YOUR_ARLO_SERIAL")
ARLO_AUDIO_PORT = 5000
ARLO_MIC_PORT = 15004
ARLO_STREAM_ID = 2
ARLO_MIC_STREAM_ID = 3
ARLO_PT = 97
ARLO_MIC_SDP = "/tmp/arlo_mic.sdp"

CHIME_PRESETS: dict[str, tuple[str, str]] = {
    "classic": (
        "Classic Ding-Dong",
        "aevalsrc=0.45*sin(2*PI*659.25*t)*exp(-3.2*t)*(t<0.65)+0.45*sin(2*PI*523.25*(t-0.65))*exp(-2.6*(t-0.65))*(t>=0.65):s=48000:d=1.8",
    ),
    "soft": (
        "Soft Warm Chime",
        "aevalsrc=0.35*(sin(2*PI*523.25*t)+0.4*sin(2*PI*783.99*t))*exp(-3.5*t)*(t<0.7)+0.35*(sin(2*PI*392.0*(t-0.7))+0.4*sin(2*PI*659.25*(t-0.7)))*exp(-2.8*(t-0.7))*(t>=0.7):s=48000:d=2.0",
    ),
    "modern": (
        "Modern Triple Chime",
        "aevalsrc=0.4*sin(2*PI*587.33*t)*exp(-5*t)*(t<0.35)+0.4*sin(2*PI*739.99*(t-0.35))*exp(-5*(t-0.35))*(t>=0.35)*(t<0.7)+0.45*sin(2*PI*880.0*(t-0.7))*exp(-3*(t-0.7))*(t>=0.7):s=48000:d=1.8",
    ),
    "westminster": (
        "Westminster 4-Note",
        "aevalsrc=0.4*sin(2*PI*659.25*t)*exp(-4*t)*(t<0.45)+0.4*sin(2*PI*523.25*(t-0.45))*exp(-4*(t-0.45))*(t>=0.45)*(t<0.9)+0.4*sin(2*PI*587.33*(t-0.9))*exp(-4*(t-0.9))*(t>=0.9)*(t<1.35)+0.45*sin(2*PI*392.0*(t-1.35))*exp(-2.5*(t-1.35))*(t>=1.35):s=48000:d=2.4",
    ),
}

VOICEMAIL_MODES = ("local_amd", "press_one", "off")

_active_lock = asyncio.Lock()
_chime_proc: asyncio.subprocess.Process | None = None
_last_ring_ts = 0.0
_pending_groups: dict[str, list[str]] = {}
_ring_groups: dict[str, dict] = {}
_recent_calls: deque[dict] = deque(maxlen=15)


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] [twilio-bridge] {msg}", flush=True)


def normalize_e164(raw: str) -> str:
    s = re.sub(r"[\s\-\(\)]+", "", (raw or "").strip())
    if s.startswith("00"):
        s = "+" + s[2:]
    elif re.fullmatch(r"07\d{9}", s):
        s = "+44" + s[1:]
    elif re.fullmatch(r"447\d{9}", s):
        s = "+" + s
    return s


def load_config() -> dict:
    default_targets = []
    for n in os.environ.get("CALL_TARGETS", "").split(","):
        num = normalize_e164(n)
        if num:
            default_targets.append({
                "name": num,
                "number": num,
                "ring_on_doorbell": True,
                "allow_inbound": True,
            })
    defaults = {
        "enabled": True,
        "call_targets": default_targets,
        "voicemail_mode": "local_amd",
        "ring_timeout_sec": 18,
        "max_call_duration_sec": 180,
        "cooldown_sec": 30,
        "doorbell_silent_mode": False,
        "custom_chime_enabled": False,
        "custom_chime_tone": "classic",
        "away_message_enabled": True,
    }
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            defaults.update(data)
            if defaults.get("voicemail_mode") not in VOICEMAIL_MODES:
                defaults["voicemail_mode"] = "local_amd"
    except Exception as e:
        log(f"Using default config ({e})")
    return defaults


def save_config(cfg: dict) -> None:
    data = json.dumps(cfg, indent=2) + "\n"
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def is_local_request(request: web.Request) -> bool:
    return request.remote in ("127.0.0.1", "::1") and "X-Forwarded-For" not in request.headers


def verify_twilio_signature(request: web.Request, params: dict[str, str]) -> bool:
    if not TWILIO_AUTH_TOKEN:
        log("WARNING: TWILIO_AUTH_TOKEN empty; rejecting request")
        return False
    sig = request.headers.get("X-Twilio-Signature", "")
    if not sig:
        return False
    qs = f"?{request.query_string}" if request.query_string else ""
    base_no_port = re.sub(r":\d+$", "", PUBLIC_BASE_URL)
    candidates = [
        f"{PUBLIC_BASE_URL}{request.path}{qs}",
        f"{base_no_port}{request.path}{qs}",
        f"{base_no_port}:443{request.path}{qs}",
    ]
    sorted_params = "".join(f"{k}{params[k]}" for k in sorted(params.keys()))
    for url in candidates:
        data = url + sorted_params
        digest = hmac.new(TWILIO_AUTH_TOKEN.encode("utf-8"), data.encode("utf-8"), hashlib.sha1).digest()
        expected = base64.b64encode(digest).decode("utf-8")
        if hmac.compare_digest(expected, sig):
            return True
    log(f"Signature mismatch (host={request.host}, candidates={candidates}, param_count={len(params)})")
    return False


async def arlo_post(session: aiohttp.ClientSession, endpoint: str, payload: dict) -> bool:
    url = f"{ARLO_API_BASE}/device/{ARLO_SERIAL}/{endpoint}"
    label = payload.get("Type", endpoint)
    try:
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=3)) as resp:
            txt = (await resp.text()).strip()
            log(f"arlo {label} -> {resp.status} {txt}")
            return resp.status == 200
    except Exception as e:
        log(f"arlo {label} error: {e}")
        return False


async def arlo_rtp_invite(session: aiohttp.ClientSession) -> None:
    await arlo_post(session, "message", {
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


async def arlo_rtp_request(session: aiohttp.ClientSession) -> None:
    await arlo_post(session, "message", {
        "Type": "rtpRequest",
        "ID": 60,
        "AudioStream": {
            "PayloadType": ARLO_PT,
            "PayloadTypeString": "OPUS",
            "Port": ARLO_MIC_PORT,
            "ID": ARLO_MIC_STREAM_ID,
        },
    })


async def arlo_rtp_bye(session: aiohttp.ClientSession, streams: list[int] | None = None) -> None:
    await arlo_post(session, "message", {
        "Type": "rtpBye",
        "ID": 61,
        "Streams": streams or [ARLO_MIC_STREAM_ID, ARLO_STREAM_ID],
        "EndOfCall": True,
    })


async def stop_active_chime() -> None:
    global _chime_proc
    if _chime_proc and _chime_proc.returncode is None:
        try:
            _chime_proc.terminate()
            await asyncio.wait_for(_chime_proc.wait(), timeout=1.0)
        except Exception:
            try:
                _chime_proc.kill()
            except Exception:
                pass
    _chime_proc = None


async def play_custom_chime(session: aiohttp.ClientSession, tone: str) -> bool:
    global _chime_proc
    if _active_lock.locked():
        return False
    _, expr = CHIME_PRESETS.get(tone, CHIME_PRESETS["classic"])
    await stop_active_chime()
    await arlo_rtp_invite(session)
    try:
        _chime_proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-re", "-f", "lavfi", "-i", expr,
            "-c:a", "libopus", "-ar", "48000", "-ac", "1", "-b:a", "32k",
            "-application", "voip", "-frame_duration", "20",
            "-payload_type", str(ARLO_PT), "-flush_packets", "1",
            "-f", "rtp", f"rtp://{ARLO_IP}:{ARLO_AUDIO_PORT}",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(_chime_proc.wait(), timeout=5.0)
    except Exception as e:
        log(f"Chime play interrupted/error: {e}")
    finally:
        _chime_proc = None
        if not _active_lock.locked():
            await arlo_rtp_bye(session, [ARLO_STREAM_ID])
    return True



async def play_away_message(session: aiohttp.ClientSession) -> bool:
    global _chime_proc
    if _active_lock.locked() or not os.path.exists(AWAY_WAV_PATH):
        return False
    log("All phones unanswered/voicemail -> playing away message on doorbell speaker")
    await stop_active_chime()
    await arlo_rtp_invite(session)
    try:
        _chime_proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-re", "-i", AWAY_WAV_PATH,
            "-af", "volume=1.5",
            "-c:a", "libopus", "-ar", "48000", "-ac", "1", "-b:a", "32k",
            "-application", "voip", "-frame_duration", "20",
            "-payload_type", str(ARLO_PT), "-flush_packets", "1",
            "-f", "rtp", f"rtp://{ARLO_IP}:{ARLO_AUDIO_PORT}",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(_chime_proc.wait(), timeout=8.0)
    except Exception as e:
        log(f"Away message play error: {e}")
    finally:
        _chime_proc = None
        if not _active_lock.locked():
            await arlo_rtp_bye(session, [ARLO_STREAM_ID])
    return True


async def mark_leg_unanswered(session: aiohttp.ClientSession, group_id: str, call_sid: str, reason: str) -> None:
    if not group_id or group_id not in _ring_groups:
        return
    grp = _ring_groups[group_id]
    if call_sid:
        grp["remaining"].discard(call_sid)
    log(f"Group {group_id}: leg {call_sid} finished ({reason}), remaining={len(grp['remaining'])}, answered={grp['answered']}")
    if not grp["remaining"] and not grp["answered"] and not grp["played_away"]:
        grp["played_away"] = True
        _ring_groups.pop(group_id, None)
        if load_config().get("away_message_enabled", True):
            asyncio.create_task(play_away_message(session))


async def twilio_api_post(session: aiohttp.ClientSession, path: str, form: dict[str, str]) -> tuple[int, str]:
    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/{path}"
    auth = aiohttp.BasicAuth(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
    async with session.post(url, data=form, auth=auth, timeout=aiohttp.ClientTimeout(total=10)) as resp:
        return resp.status, await resp.text()


async def cancel_other_legs(session: aiohttp.ClientSession, group_id: str, answered_sid: str) -> None:
    sids = _pending_groups.pop(group_id, [])
    for sid in sids:
        if sid and sid != answered_sid:
            try:
                status, _ = await twilio_api_post(session, f"Calls/{sid}.json", {"Status": "canceled"})
                log(f"Canceled sibling leg {sid} -> {status}")
            except Exception as e:
                log(f"Failed canceling sibling leg {sid}: {e}")


async def hangup_call_sid(session: aiohttp.ClientSession, call_sid: str) -> None:
    if not call_sid:
        return
    try:
        status, _ = await twilio_api_post(session, f"Calls/{call_sid}.json", {"Status": "completed"})
        log(f"Completed/hung up call {call_sid} -> {status}")
    except Exception as e:
        log(f"Failed hanging up {call_sid}: {e}")


def stream_twiml(direction: str, group_id: str = "", call_sid: str = "", screen_amd: bool = False) -> str:
    ws_url = PUBLIC_BASE_URL.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/media"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        "<Connect>"
        f'<Stream url="{escape(ws_url)}">'
        f'<Parameter name="token" value="{escape(STREAM_SECRET)}"/>'
        f'<Parameter name="direction" value="{escape(direction)}"/>'
        f'<Parameter name="group" value="{escape(group_id)}"/>'
        f'<Parameter name="call_sid" value="{escape(call_sid)}"/>'
        f'<Parameter name="screen_amd" value="{"1" if screen_amd else "0"}"/>'
        "</Stream>"
        "</Connect>"
        "</Response>"
    )


VOICEMAIL_PHRASES = (
    "voicemail",
    "record your message",
    "after the tone",
    "after the beep",
    "at the tone",
    "leave a message",
    "leave your message",
    "forwarded to",
    "not available",
    "unavailable",
    "cannot take your call",
    "can't take your call",
    "unable to take",
    "please leave",
    "finished recording",
    "hang up or press",
    "mailbox",
    "the person you",
    "welcome to",
)


def mulaw8k_to_wav16k(mulaw_bytes: bytes) -> bytes:
    pcm8k = audioop.ulaw2lin(mulaw_bytes, 2)
    pcm16k, _ = audioop.ratecv(pcm8k, 2, 1, 8000, 16000, None)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm16k)
    return buf.getvalue()


async def whisper_check_voicemail(session: aiohttp.ClientSession, mulaw_bytes: bytes) -> tuple[bool, str]:
    whisper_url = os.environ.get("WHISPER_URL", "").strip()
    if not whisper_url:
        return False, ""
    try:
        wav_bytes = mulaw8k_to_wav16k(mulaw_bytes)
        form = aiohttp.FormData()
        form.add_field("file", wav_bytes, filename="clip.wav", content_type="audio/wav")
        form.add_field("language", "en")
        async with session.post(
            whisper_url,
            data=form,
            timeout=aiohttp.ClientTimeout(total=4),
        ) as resp:
            if resp.status != 200:
                return False, ""
            data = await resp.json()
            text = (data.get("text") or "").strip()
            low = text.lower()
            for phrase in VOICEMAIL_PHRASES:
                if phrase in low:
                    return True, text
            return False, text
    except Exception as e:
        log(f"Whisper voicemail check error: {e}")
        return False, ""


class FastLocalAMD:
    """Zero-cost fast local voicemail detector (decides in 0.7s-1.8s)."""
    VOICE_RMS_THRESHOLD = 350
    QUIET_HUMAN_PKTS = 35       # 0.70s silence from pickup -> human!
    SHORT_PAUSE_PKTS = 15       # 0.30s silence after short greeting -> human!
    VOICEMAIL_RUN_PKTS = 58     # 1.16s continuous speech -> carrier voicemail!
    MAX_PKTS = 90               # 1.80s hard cap
    MAX_MICRO_GAP = 14          # 280ms sentence pause stays in same speech run

    def __init__(self) -> None:
        self.total_pkts = 0
        self.speech_pkts = 0
        self.speech_run = 0
        self.micro_gap = 0
        self.silence_after_speech = 0
        self.buffer: list[bytes] = []
        self.decision: str | None = None

    def feed(self, mulaw_chunk: bytes) -> str | None:
        if self.decision is not None:
            return self.decision
        self.total_pkts += 1
        self.buffer.append(mulaw_chunk)
        # Keep only last ~0.6s (30 pkts) buffered to replay short "Hello?" cleanly
        if len(self.buffer) > 30:
            self.buffer.pop(0)

        pcm = audioop.ulaw2lin(mulaw_chunk, 2)
        rms = audioop.rms(pcm, 2)
        is_voice = rms > self.VOICE_RMS_THRESHOLD

        if is_voice:
            self.speech_pkts += 1
            self.speech_run += 1 + self.micro_gap
            self.micro_gap = 0
            self.silence_after_speech = 0
            if self.speech_run >= self.VOICEMAIL_RUN_PKTS:
                self.decision = "machine"
                return self.decision
        else:
            if self.speech_run > 0:
                self.micro_gap += 1
                self.silence_after_speech += 1
                if self.micro_gap > self.MAX_MICRO_GAP:
                    # Speech ended; if it was a short greeting (<1.1s) + 0.3s pause -> human!
                    if 6 <= self.speech_run <= 55 and self.silence_after_speech >= self.SHORT_PAUSE_PKTS:
                        self.decision = "human_greeting"
                        return self.decision
                    self.speech_run = 0
                    self.micro_gap = 0

        if self.total_pkts >= self.QUIET_HUMAN_PKTS and self.speech_pkts <= 4:
            self.decision = "human_quiet"
            return self.decision

        if self.total_pkts >= self.MAX_PKTS:
            self.decision = "machine" if self.speech_pkts >= 45 else "human_timeout"
            return self.decision

        return None


async def handle_health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def handle_api_get_config(request: web.Request) -> web.Response:
    if not is_local_request(request):
        return web.Response(status=403, text="forbidden")
    cfg = load_config()
    return web.json_response({
        "config": cfg,
        "twilio_from": TWILIO_FROM_NUMBER,
        "call_active": _active_lock.locked(),
        "last_ring_ts": _last_ring_ts,
        "chime_presets": [{"id": k, "label": v[0]} for k, v in CHIME_PRESETS.items()],
        "recent_calls": list(_recent_calls),
    })


async def handle_api_put_config(request: web.Request) -> web.Response:
    if not is_local_request(request):
        return web.Response(status=403, text="forbidden")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid json"}, status=400)

    old_cfg = load_config()
    new_cfg = dict(old_cfg)

    if "enabled" in body:
        new_cfg["enabled"] = bool(body["enabled"])
    if "voicemail_mode" in body and body["voicemail_mode"] in VOICEMAIL_MODES:
        new_cfg["voicemail_mode"] = body["voicemail_mode"]
    if "ring_timeout_sec" in body:
        new_cfg["ring_timeout_sec"] = max(10, min(45, int(body["ring_timeout_sec"])))
    if "max_call_duration_sec" in body:
        new_cfg["max_call_duration_sec"] = max(30, min(600, int(body["max_call_duration_sec"])))
    if "cooldown_sec" in body:
        new_cfg["cooldown_sec"] = max(5, min(120, int(body["cooldown_sec"])))
    if "doorbell_silent_mode" in body:
        new_cfg["doorbell_silent_mode"] = bool(body["doorbell_silent_mode"])
    if "away_message_enabled" in body:
        new_cfg["away_message_enabled"] = bool(body["away_message_enabled"])
    if "custom_chime_enabled" in body:
        new_cfg["custom_chime_enabled"] = bool(body["custom_chime_enabled"])
    if "custom_chime_tone" in body and body["custom_chime_tone"] in CHIME_PRESETS:
        new_cfg["custom_chime_tone"] = body["custom_chime_tone"]

    if "call_targets" in body and isinstance(body["call_targets"], list):
        cleaned = []
        seen = set()
        for item in body["call_targets"]:
            if not isinstance(item, dict):
                continue
            raw_num = str(item.get("number", ""))
            num = normalize_e164(raw_num)
            if not re.fullmatch(r"\+\d{8,15}", num):
                return web.json_response({"error": f"Invalid phone number: {raw_num}"}, status=400)
            if num in seen:
                continue
            seen.add(num)
            cleaned.append({
                "name": str(item.get("name", "")).strip()[:40] or num,
                "number": num,
                "ring_on_doorbell": bool(item.get("ring_on_doorbell", True)),
                "allow_inbound": bool(item.get("allow_inbound", True)),
            })
        new_cfg["call_targets"] = cleaned

    save_config(new_cfg)

    if new_cfg["doorbell_silent_mode"] != old_cfg.get("doorbell_silent_mode"):
        await arlo_post(request.app["http"], "registerset", {"SilentMode": new_cfg["doorbell_silent_mode"]})

    vm = new_cfg["voicemail_mode"]
    log(f"Config updated via API: targets={len(new_cfg['call_targets'])}, enabled={new_cfg['enabled']}, voicemail_mode={vm}")
    return web.json_response({"ok": True, "config": new_cfg})



async def handle_api_away_test(request: web.Request) -> web.Response:
    if not is_local_request(request):
        return web.Response(status=403, text="forbidden")
    asyncio.create_task(play_away_message(request.app["http"]))
    return web.json_response({"ok": True})


async def handle_twiml_status(request: web.Request) -> web.Response:
    form = dict(await request.post())
    if not verify_twilio_signature(request, form):
        return web.Response(status=403, text="invalid signature")
    gid = request.query.get("group", "")
    call_sid = form.get("CallSid", "")
    call_status = form.get("CallStatus", "")
    if gid and call_status in ("completed", "no-answer", "busy", "failed", "canceled"):
        await mark_leg_unanswered(request.app["http"], gid, call_sid, f"status:{call_status}")
    return web.Response(text="ok")


async def handle_api_chime_test(request: web.Request) -> web.Response:
    if not is_local_request(request):
        return web.Response(status=403, text="forbidden")
    try:
        body = await request.json()
    except Exception:
        body = {}
    cfg = load_config()
    tone = body.get("tone") or cfg.get("custom_chime_tone", "classic")
    if tone not in CHIME_PRESETS:
        tone = "classic"
    asyncio.create_task(play_custom_chime(request.app["http"], tone))
    return web.json_response({"ok": True, "tone": tone})



async def handle_internal_protect_answered(request: web.Request) -> web.Response:
    if not is_local_request(request):
        return web.Response(status=403, text="forbidden")
    session: aiohttp.ClientSession = request.app["http"]
    await stop_active_chime()
    canceled = 0
    for gid in list(_ring_groups.keys()):
        _ring_groups[gid]["answered"] = True
        sids = _pending_groups.pop(gid, [])
        for sid in sids:
            asyncio.create_task(twilio_api_post(session, f"Calls/{sid}.json", {"Status": "canceled"}))
            canceled += 1
    log(f"Answered via UniFi Protect Talk -> suppressed away message and canceled {canceled} ringing phone leg(s)")
    return web.json_response({"ok": True, "canceled": canceled})


async def handle_internal_ring(request: web.Request) -> web.Response:
    global _last_ring_ts
    if not is_local_request(request):
        return web.Response(status=403, text="forbidden")

    cfg = load_config()
    session: aiohttp.ClientSession = request.app["http"]

    if cfg.get("custom_chime_enabled"):
        asyncio.create_task(play_custom_chime(session, cfg.get("custom_chime_tone", "classic")))

    if not cfg.get("enabled", True):
        log("Ring ignored: phone calls disabled in config")
        return web.json_response({"status": "disabled"})

    now = time.time()
    cooldown = float(cfg.get("cooldown_sec", 30))
    if _active_lock.locked():
        log("Ring ignored: call already active")
        return web.json_response({"status": "busy"})
    if (now - _last_ring_ts) < cooldown:
        log(f"Ring ignored: cooldown ({now - _last_ring_ts:.1f}s < {cooldown}s)")
        return web.json_response({"status": "cooldown"})

    try:
        req_body = await request.json()
    except Exception:
        req_body = {}
    override_to = normalize_e164(str(req_body.get("to", ""))) if isinstance(req_body, dict) else ""
    targets = [override_to] if override_to else [t["number"] for t in cfg.get("call_targets", []) if t.get("ring_on_doorbell")]
    if not (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER and targets):
        log("Ring ignored: Twilio env or ring targets empty")
        return web.json_response({"status": "unconfigured"}, status=503)

    _last_ring_ts = now
    gid = secrets.token_hex(8)
    sids: list[str] = []
    twiml_url = f"{PUBLIC_BASE_URL}/twiml/outbound?group={gid}"
    ring_timeout = str(int(cfg.get("ring_timeout_sec", 18)))
    max_dur = str(int(cfg.get("max_call_duration_sec", 180)))

    for target in targets:
        try:
            status, body = await twilio_api_post(session, "Calls.json", {
                "From": TWILIO_FROM_NUMBER,
                "To": target,
                "Url": twiml_url,
                "Method": "POST",
                "Timeout": ring_timeout,
                "TimeLimit": max_dur,
                "StatusCallback": f"{PUBLIC_BASE_URL}/twiml/status?group={gid}",
                "StatusCallbackMethod": "POST",
            })
            if status in (200, 201):
                sid = json.loads(body).get("sid", "")
                if sid:
                    sids.append(sid)
                log(f"Initiated outbound ring call to {target} (sid={sid}, timeout={ring_timeout}s, limit={max_dur}s)")
            else:
                log(f"Twilio outbound call to {target} failed ({status}): {body[:300]}")
        except Exception as e:
            log(f"Twilio outbound call to {target} exception: {e}")

    if sids:
        _pending_groups[gid] = sids
        _ring_groups[gid] = {"remaining": set(sids), "answered": False, "played_away": False}
        _recent_calls.appendleft({"ts": int(now), "direction": "outbound", "targets": targets, "status": "ringing"})
    return web.json_response({"status": "calling", "group": gid, "sids": sids})


async def handle_twiml_outbound(request: web.Request) -> web.Response:
    form = dict(await request.post())
    if not verify_twilio_signature(request, form):
        log(f"Rejected /twiml/outbound: invalid signature from {request.remote}")
        return web.Response(status=403, text="invalid signature")

    cfg = load_config()
    gid = request.query.get("group", "")
    call_sid = form.get("CallSid", "")
    to_num = form.get("To", "")
    vm_mode = cfg.get("voicemail_mode", "local_amd")

    if _active_lock.locked():
        log(f"Outbound leg {call_sid} ({to_num}) answered after another phone already connected -> hanging up")
        return web.Response(
            text='<?xml version="1.0" encoding="UTF-8"?><Response><Say voice="Polly.Amy">Already answered.</Say><Hangup/></Response>',
            content_type="text/xml",
        )

    if vm_mode == "press_one":
        log(f"Outbound leg picked up (CallSid={call_sid}, To={to_num}) -> Press-1 screening")
        action = f"{PUBLIC_BASE_URL}/twiml/outbound-accept?group={gid}"
        twiml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response>"
            f'<Gather numDigits="1" timeout="6" action="{escape(action)}" method="POST">'
            '<Say voice="Polly.Amy">Front door. Press 1 to answer.</Say>'
            "</Gather>"
            "<Hangup/>"
            "</Response>"
        )
        return web.Response(text=twiml, content_type="text/xml")

    if vm_mode == "local_amd":
        log(f"Outbound leg picked up (CallSid={call_sid}, To={to_num}) -> fast local AMD screening")
        return web.Response(
            text=stream_twiml("outbound", group_id=gid, call_sid=call_sid, screen_amd=True),
            content_type="text/xml",
        )

    log(f"Outbound call answered directly (CallSid={call_sid}, To={to_num}, group={gid})")
    if gid:
        asyncio.create_task(cancel_other_legs(request.app["http"], gid, call_sid))
    return web.Response(text=stream_twiml("outbound", group_id=gid, call_sid=call_sid, screen_amd=False), content_type="text/xml")


async def handle_twiml_outbound_accept(request: web.Request) -> web.Response:
    form = dict(await request.post())
    if not verify_twilio_signature(request, form):
        log(f"Rejected /twiml/outbound-accept: invalid signature from {request.remote}")
        return web.Response(status=403, text="invalid signature")

    digits = form.get("Digits", "").strip()
    gid = request.query.get("group", "")
    call_sid = form.get("CallSid", "")
    to_num = form.get("To", "")

    if digits != "1":
        log(f"Outbound leg {call_sid} ({to_num}) did not press 1 (digits={digits!r}) -> hanging up (likely voicemail)")
        return web.Response(
            text='<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>',
            content_type="text/xml",
        )

    if _active_lock.locked():
        return web.Response(
            text='<?xml version="1.0" encoding="UTF-8"?><Response><Say voice="Polly.Amy">Already answered.</Say><Hangup/></Response>',
            content_type="text/xml",
        )

    log(f"Human confirmed (pressed 1) on {to_num} (CallSid={call_sid}) -> connecting live to doorbell!")
    if gid:
        asyncio.create_task(cancel_other_legs(request.app["http"], gid, call_sid))
    _recent_calls.appendleft({"ts": int(time.time()), "direction": "outbound", "targets": [to_num], "status": "answered"})
    return web.Response(text=stream_twiml("outbound", group_id=gid, call_sid=call_sid, screen_amd=False), content_type="text/xml")


async def handle_twiml_inbound(request: web.Request) -> web.Response:
    form = dict(await request.post())
    if not verify_twilio_signature(request, form):
        log(f"Rejected /twiml/inbound: invalid signature from {request.remote}")
        return web.Response(status=403, text="invalid signature")

    cfg = load_config()
    allowlist = {t["number"] for t in cfg.get("call_targets", []) if t.get("allow_inbound")}
    caller = normalize_e164(form.get("From", ""))
    call_sid = form.get("CallSid", "")
    if caller not in allowlist:
        log(f"Rejected unauthorized inbound caller {caller} (CallSid={call_sid})")
        return web.Response(
            text='<?xml version="1.0" encoding="UTF-8"?><Response><Reject reason="rejected"/></Response>',
            content_type="text/xml",
        )

    log(f"Authorized inbound drop-in call from {caller} (CallSid={call_sid})")
    _recent_calls.appendleft({"ts": int(time.time()), "direction": "inbound", "targets": [caller], "status": "answered"})
    return web.Response(text=stream_twiml("inbound", call_sid=call_sid, screen_amd=False), content_type="text/xml")


async def handle_media_ws(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=20.0)
    await ws.prepare(request)
    session: aiohttp.ClientSession = request.app["http"]
    cfg = load_config()
    max_dur = int(cfg.get("max_call_duration_sec", 180))

    stream_sid = ""
    group_id = ""
    call_sid = ""
    amd: FastLocalAMD | None = None
    watchdog_enabled = False
    watchdog_buf = bytearray()
    watchdog_speech = 0
    watchdog_checks = 0
    watchdog_tasks: list[asyncio.Task] = []
    spkr_proc = None
    mic_proc = None
    mic_task = None
    max_timer = None
    acquired = False
    spkr_opened = False
    mic_opened = False
    in_pkts = 0
    out_pkts = 0

    async def open_speaker_and_claim(replay_chunks: list[bytes]) -> bool:
        nonlocal acquired, spkr_opened, spkr_proc, mic_opened, mic_proc, mic_task, max_timer
        if _active_lock.locked():
            log(f"Another leg already claimed doorbell -> closing {call_sid}")
            await hangup_call_sid(session, call_sid)
            await ws.close()
            return False

        await stop_active_chime()
        await _active_lock.acquire()
        acquired = True

        if group_id:
            if group_id in _ring_groups:
                _ring_groups[group_id]["answered"] = True
            asyncio.create_task(cancel_other_legs(session, group_id, call_sid))

        async def enforce_max_duration():
            await asyncio.sleep(max_dur)
            log(f"Max call duration ({max_dur}s) reached -> closing stream")
            await hangup_call_sid(session, call_sid)
            await ws.close()

        max_timer = asyncio.create_task(enforce_max_duration())

        with open(ARLO_MIC_SDP, "w") as f:
            f.write(
                "v=0\n"
                "o=- 0 0 IN IP4 127.0.0.1\n"
                "s=ArloMic\n"
                "c=IN IP4 0.0.0.0\n"
                "t=0 0\n"
                f"m=audio {ARLO_MIC_PORT} RTP/AVP {ARLO_PT}\n"
                f"a=rtpmap:{ARLO_PT} opus/48000/2\n"
            )

        mic_proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-fflags", "+nobuffer+discardcorrupt", "-flags", "low_delay",
            "-probesize", "32", "-analyzeduration", "0",
            "-reorder_queue_size", "0", "-protocol_whitelist", "file,udp,rtp",
            "-i", ARLO_MIC_SDP,
            "-af", "highpass=f=200,lowpass=f=3400,volume=10dB",
            "-flush_packets", "1",
            "-f", "mulaw", "-ar", "8000", "-ac", "1", "pipe:1",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
        )

        await asyncio.gather(
            arlo_rtp_invite(session),
            arlo_rtp_request(session),
        )
        spkr_opened = True
        mic_opened = True

        spkr_proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-fflags", "+nobuffer", "-flags", "low_delay",
            "-probesize", "32", "-analyzeduration", "0",
            "-f", "mulaw", "-ar", "8000", "-ac", "1", "-i", "pipe:0",
            "-af", "volume=1.4",
            "-c:a", "libopus", "-ar", "48000", "-ac", "1", "-b:a", "32k",
            "-application", "voip", "-frame_duration", "20",
            "-payload_type", str(ARLO_PT), "-flush_packets", "1",
            "-f", "rtp", f"rtp://{ARLO_IP}:{ARLO_AUDIO_PORT}",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
        )

        if replay_chunks and spkr_proc.stdin:
            for ch in replay_chunks:
                spkr_proc.stdin.write(ch)
            await spkr_proc.stdin.drain()

        async def pump_mic_to_phone():
            nonlocal out_pkts
            assert mic_proc and mic_proc.stdout
            try:
                while not ws.closed:
                    chunk = await mic_proc.stdout.readexactly(160)
                    out_pkts += 1
                    await ws.send_str(json.dumps({
                        "event": "media",
                        "streamSid": stream_sid,
                        "media": {"payload": base64.b64encode(chunk).decode("ascii")},
                    }))
            except asyncio.IncompleteReadError:
                log("Arlo mic ffmpeg EOF")
            except asyncio.CancelledError:
                pass
            except Exception as e:
                log(f"Mic pump error: {e}")

        mic_task = asyncio.create_task(pump_mic_to_phone())
        return True

    try:
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                    break
                continue

            evt = json.loads(msg.data)
            etype = evt.get("event")

            if etype == "connected":
                log("Twilio Media Stream connected")
            elif etype == "start":
                start_info = evt.get("start") or {}
                custom = start_info.get("customParameters") or {}
                if not hmac.compare_digest(custom.get("token", ""), STREAM_SECRET):
                    log("Rejected Media Stream: invalid stream token")
                    await ws.close(code=4003, message=b"unauthorized")
                    return ws

                stream_sid = start_info.get("streamSid") or evt.get("streamSid", "")
                direction = custom.get("direction", "?")
                group_id = custom.get("group", "")
                call_sid = custom.get("call_sid", "") or start_info.get("callSid", "")
                screen_amd = custom.get("screen_amd", "0") == "1"
                log(f"Media Stream started (direction={direction}, streamSid={stream_sid}, local_amd={screen_amd})")

                if screen_amd:
                    amd = FastLocalAMD()
                    watchdog_enabled = True
                else:
                    if not await open_speaker_and_claim([]):
                        return ws

            elif etype == "media":
                b64 = (evt.get("media") or {}).get("payload", "")
                if not b64:
                    continue
                raw = base64.b64decode(b64)
                in_pkts += 1

                if amd is not None and not spkr_opened:
                    decision = amd.feed(raw)
                    if decision is None:
                        continue
                    elapsed_ms = amd.total_pkts * 20
                    if decision == "machine":
                        log(f"Local AMD detected VOICEMAIL in {elapsed_ms}ms (speech_pkts={amd.speech_pkts}) -> blocking & hanging up {call_sid}!")
                        await hangup_call_sid(session, call_sid)
                        await mark_leg_unanswered(session, group_id, call_sid, "local_amd_voicemail")
                        await ws.close()
                        break
                    log(f"Local AMD confirmed HUMAN ({decision}) in {elapsed_ms}ms -> opening doorbell live!")
                    replay = amd.buffer if decision == "human_greeting" else []
                    amd = None
                    if not await open_speaker_and_claim(replay):
                        break
                    continue

                if watchdog_enabled and in_pkts <= 600 and watchdog_checks < 3:
                    watchdog_buf.extend(raw)
                    if audioop.rms(audioop.ulaw2lin(raw, 2), 2) > 350:
                        watchdog_speech += 1
                    # Every ~3s (24000 bytes mulaw = 3.0s) if speech heard, verify with local Thor Whisper
                    if len(watchdog_buf) >= 24000:
                        clip = bytes(watchdog_buf)
                        has_speech = watchdog_speech >= 20
                        watchdog_buf.clear()
                        watchdog_speech = 0
                        if has_speech:
                            watchdog_checks += 1
                            async def _run_whisper(audio_clip: bytes, cid: str):
                                is_vm, txt = await whisper_check_voicemail(session, audio_clip)
                                if txt:
                                    log(f"Whisper watchdog ({cid}): {txt!r} -> vm={is_vm}")
                                if is_vm and not ws.closed:
                                    log(f"Whisper watchdog caught VOICEMAIL ({txt!r}) -> hanging up {cid}!")
                                    if group_id in _ring_groups:
                                        _ring_groups[group_id]["answered"] = False
                                    await hangup_call_sid(session, cid)
                                    await mark_leg_unanswered(session, group_id, cid, "whisper_voicemail")
                                    await ws.close()
                            watchdog_tasks.append(asyncio.create_task(_run_whisper(clip, call_sid)))

                if spkr_proc and spkr_proc.stdin and not spkr_proc.stdin.is_closing():
                    spkr_proc.stdin.write(raw)
                    await spkr_proc.stdin.drain()

            elif etype == "stop":
                log(f"Media Stream stop received (phone->arlo={in_pkts} pkts, arlo->phone={out_pkts} pkts)")
                break
    except Exception as e:
        log(f"Media Stream exception: {e}")
    finally:
        try:
            for proc in (spkr_proc, mic_proc):
                if proc:
                    try:
                        if proc.stdin and not proc.stdin.is_closing():
                            proc.stdin.close()
                    except Exception:
                        pass
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            for task in (mic_task, max_timer, *watchdog_tasks):
                if task and not task.done():
                    task.cancel()
                    try:
                        await asyncio.wait_for(task, timeout=0.5)
                    except BaseException:
                        pass
            for proc in (spkr_proc, mic_proc):
                if proc and proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except BaseException:
                        try:
                            proc.kill()
                            await asyncio.wait_for(proc.wait(), timeout=0.5)
                        except BaseException:
                            pass
            if spkr_opened or mic_opened:
                try:
                    await asyncio.wait_for(arlo_rtp_bye(session), timeout=3.0)
                except BaseException as e:
                    log(f"rtpBye cleanup error: {e}")
        finally:
            if acquired and _active_lock.locked():
                _active_lock.release()
        log(f"Call session ended (phone->arlo={in_pkts} pkts, arlo->phone={out_pkts} pkts)")
    return ws


async def on_startup(app: web.Application) -> None:
    app["http"] = aiohttp.ClientSession()
    cfg = load_config()
    targets = [t["number"] for t in cfg.get("call_targets", []) if t.get("ring_on_doorbell")]
    vm = cfg.get("voicemail_mode", "local_amd")
    log(
        f"Ready on http://{LISTEN_HOST}:{LISTEN_PORT} (public={PUBLIC_BASE_URL}, "
        f"from={TWILIO_FROM_NUMBER or 'UNSET'}, targets={targets}, "
        f"voicemail_mode={vm}, ring_timeout={cfg.get('ring_timeout_sec')}s, max_dur={cfg.get('max_call_duration_sec')}s)"
    )


async def on_cleanup(app: web.Application) -> None:
    await stop_active_chime()
    await app["http"].close()


def main() -> None:
    app = web.Application()
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/config", handle_api_get_config)
    app.router.add_put("/api/config", handle_api_put_config)
    app.router.add_post("/api/chime-test", handle_api_chime_test)
    app.router.add_post("/api/away-test", handle_api_away_test)
    app.router.add_post("/twiml/status", handle_twiml_status)
    app.router.add_post("/internal/ring", handle_internal_ring)
    app.router.add_post("/internal/protect-answered", handle_internal_protect_answered)
    app.router.add_post("/twiml/outbound", handle_twiml_outbound)
    app.router.add_post("/twiml/outbound-accept", handle_twiml_outbound_accept)
    app.router.add_post("/twiml/inbound", handle_twiml_inbound)
    app.router.add_get("/media", handle_media_ws)
    web.run_app(app, host=LISTEN_HOST, port=LISTEN_PORT, print=None)


if __name__ == "__main__":
    main()
