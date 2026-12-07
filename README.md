# arlo-unifi-doorbell

Run an **Arlo Essential Wired Video Doorbell (`AVD1001`)** 100% locally in **UniFi Protect** — no Arlo cloud, no subscription, and no physical SmartHub required — with:

- **2K Live View (`1536×1536`) + Continuous Playback** in UniFi Protect (HQ / Med / Low tiers)
- **Native Doorbell Rings & PIR Motion** in UniFi Protect (`Last Ring`, Alarm Manager push notifications, Paired Chimes)
- **Full-Duplex 2-Way Audio in UniFi Protect** (mobile app ADTS AAC + web browser RTP Opus) using the `AVD1001`'s local VoIP protocol
- **Optional Cellular Phone Calling via Twilio Media Streams** (simultaneous ring, first-answer-wins, inbound drop-in with strict caller-ID allowlist, £0 local voicemail detection + optional local Whisper watchdog, custom away voice message, and automatic phone-ring cancellation if answered in UniFi Protect)

---

## Key Technical Discoveries

### 1. Full-Duplex Local 2-Way Audio on Arlo `AVD1001` (`rtpInvite` + `rtpRequest` + `rtpBye`)
Older `arlo-cam-api` documentation describes sending G.711 `pcm_mulaw` (`8 kHz`) to UDP port `5000` (which worked on Arlo Pro `VMC4030` cameras). The **`AVD1001` Essential Wired Video Doorbell** ignores uninvited `pcm_mulaw` on UDP `:5000` and instead uses a symmetric **Opus (Payload Type `97`, `32 kbps`, `48 kHz`)** handshake over TCP:

1. **Open Doorbell Speaker (Phone/Protect → Arlo UDP `:5000`):**
   ```json
   {
     "Type": "rtpInvite",
     "ID": 59,
     "AudioStream": {
       "PayloadType": 97,
       "PayloadTypeString": "OPUS",
       "Bitrate": 32000,
       "ID": 2
     },
     "buttonPressed": false
   }
   ```
   The doorbell responds `Ack` with `"Port": 5000` and immediately plays incoming RFC 7587 Opus RTP (PT `97`, 20 ms VoIP frames) full-duplex while RTSP video continues uninterrupted.

2. **Open Low-Latency Doorbell Mic (Arlo → Host UDP `:15004`):**
   ```json
   {
     "Type": "rtpRequest",
     "ID": 60,
     "AudioStream": {
       "PayloadType": 97,
       "PayloadTypeString": "OPUS",
       "Port": 15004,
       "ID": 3
     }
   }
   ```
   Bypasses the doorbell's RTSP video-sync buffer (~500–800 ms) and streams live 20 ms Opus PT `97` RTP directly from the microphone DSP.

3. **Clean Teardown:**
   ```json
   {
     "Type": "rtpBye",
     "ID": 61,
     "Streams": [3, 2],
     "EndOfCall": true
   }
   ```

### 2. UniFi Protect 7.x Fixes (`patches/unifi-cam-proxy-kinda-protect7-audio-talkback.patch`)
When adopting a proxied doorbell on UniFi Protect 7.x:
- **Microphone permanently locked out:** Upstream `unifi-cam-proxy-kinda` returned `"volume": 0` in `ChangeVideoSettings`, causing Protect 7.x to lock the microphone permanently (*"The microphone has been disabled. To re-enable it, you must reset the camera."*) and hide the Live View Mute/Unmute button. Changing `"volume": 100` before initial adoption unlocks both the Microphone Sensitivity slider and Live View audio.
- **Native Talk button:** Advertising `"speaker": True` in `get_feature_flags()` and handling `ChangeTalkbackSettings` (`enableSpeaker: True`, `bindPort: 7004`) makes Protect send live talkback audio to UDP `:7004` (ADTS AAC `22050 Hz` from mobile app; RTP Opus PT `111` from web browser).
- **Eliminating top-10%-image / bottom-90%-green-screen on multi-core hosts:** `libx264 -tune zerolatency` enables `sliced-threads=1` across all CPU cores (producing many H.264 slices per frame), which Protect's H.264 depacketizer cannot decode past slice #1. Disabling sliced threads (`-x264-params "slices=1:sliced-threads=0:bframes=0:rc-lookahead=0:mbtree=0:repeat-headers=1"`) and removing `-use_wallclock_as_timestamps 1` from `unifi-cam-proxy` fixes Live View and Playback completely.

---

## Architecture

```text
Arlo AVD1001 (VLAN 2: 172.14.1.100)
  ├── TCP 4100/4000 (DNAT 172.14.1.1 -> host:14100/14000) ──▶ arlo-cam-api (:15000)
  │     └── Webhooks (/buttonPressed, /motionDetected) ─────▶ arlo-webhook-bridge (:15001)
  │           ├── MQTT (arlo/front_door/doorbell & motion) ─▶ arlo-unifi-proxy ──▶ UniFi Protect
  │           └── POST /internal/ring (optional) ───────────▶ arlo-twilio-bridge (:15002)
  ├── RTSP :554/live ──▶ arlo-mediamtx (:8556) ──▶ arlo-transcoder (HQ/Med/Low single-slice H.264)
  │                                                   ├──▶ arlo-unifi-proxy ──▶ UniFi Protect
  │                                                   └──▶ arlo-go2rtc (:1984 snapshots)
  ├── UDP :5000 ◀── Opus PT 97 (rtpInvite) ◀── arlo-talkback (Protect UDP :7004) / arlo-twilio-bridge
  └── UDP :15004 (DNAT 172.14.1.1:15004 -> host:15004) ──▶ arlo-twilio-bridge (direct VoIP mic)
```

---

## Quick Setup

### 1. UniFi Network VLAN + NAT (Replace Physical Arlo SmartHub)
1. Capture your SmartHub's hidden 2.4 GHz Wi-Fi SSID & WPA2-PSK (or pair via WPS to a local AP).
2. Create a UniFi Virtual Network (e.g., `Arlo-Local`, VLAN `2`, gateway `172.14.1.1/24`) and a 2.4 GHz WPA2 (PMF Disabled) Wi-Fi network matching your SmartHub SSID on the AP nearest the doorbell. Pin the doorbell's IP (e.g., `172.14.1.100`).
3. Add 4 NAT rules on your UniFi gateway (assuming Docker host LAN IP `192.168.1.50`):
   - **Dest. NAT:** `Arlo-Local` TCP `172.14.1.1:4000` → `192.168.1.50:14000`
   - **Dest. NAT:** `Arlo-Local` TCP `172.14.1.1:4100` → `192.168.1.50:14100` *(AVD1001 registers on 4100!)*
   - **Dest. NAT:** `Arlo-Local` UDP `172.14.1.1:15004` → `192.168.1.50:15004` *(optional: direct low-latency mic for Twilio calls)*
   - **Src. NAT:** `Arlo-Local` All `192.168.1.50` → `172.14.1.1` *(makes requests from your host appear as the base station)*

### 2. Build Patched `unifi-cam-proxy-kinda` Image
```bash
git clone https://github.com/NorthernMan54/unifi-cam-proxy-kinda.git
cd unifi-cam-proxy-kinda
git apply ../patches/unifi-cam-proxy-kinda-protect7-audio-talkback.patch
docker build -t unifi-cam-proxy-kinda:local .
cd ..
```

### 3. Configure & Start
```bash
cp .env.example .env
cp config/arlo-config.yaml.example config/arlo-config.yaml
cp config/mediamtx.yml.example config/mediamtx.yml
touch arlo.db
# Generate a self-signed cert for unifi-cam-proxy
openssl req -x509 -newkey rsa:2048 -keyout client.pem -out client.pem -days 3650 -nodes -subj "/CN=camera.ubnt.dev"

# Edit .env, config/arlo-config.yaml, and config/mediamtx.yml with your IPs, serial, and Protect adoption token
# (Get Protect token from https://<PROTECT_IP>/proxy/protect/api/cameras/manage-payload)
docker compose up -d
```

Optional bitrate bump on `AVD1001` (`750 → 1000 kbps`, keeping standard `RA_PARAMS` `minQP: 24–38` / `maxbps: 1228 kbps` so 24 FPS full-colour daylight doesn't overflow the doorbell's RTP buffer):
```bash
curl -X POST http://127.0.0.1:15000/device/<YOUR_SERIAL>/registerset   -H "Content-Type: application/json"   -d '{"VideoOutputResolution":"1536sq","VideoTargetBitrate":1000}'
```

### 4. Optional: Cellular Doorbell Calls via Twilio Media Streams
```bash
cp twilio.env.example twilio.env && chmod 600 twilio.env
cp config/doorbell_phone_config.json.example config/doorbell_phone_config.json
# Expose port 15002 publicly via Tailscale Funnel (no router port forwarding):
sudo tailscale funnel --bg --https=8443 http://127.0.0.1:15002
# Point your Twilio phone number Voice Webhook (HTTP POST) to:
#   https://<your-host>.<tailnet>.ts.net:8443/twiml/inbound
docker compose --profile twilio up -d
```

Features included in `scripts/twilio_bridge.py`:
- **Simultaneous ring + first-answer-wins** across all configured numbers
- **Strict inbound caller-ID allowlist** (unknown callers receive `<Reject/>` at £0 cost)
- **Fast £0 local voicemail detection (`local_amd`)** + optional local OpenAI-compatible Whisper STT watchdog (`WHISPER_URL`) to block carrier / Apple Live Voicemail before opening the doorbell speaker
- **Automatic phone cancellation & away-message suppression** when answered via UniFi Protect Talk
- **Optional away voice clip** (`away_message.wav`) played at the door if all phones go unanswered or hit voicemail
- **Localhost-only REST API** (`GET/PUT /api/config`, `POST /api/chime-test`, `POST /api/away-test`) for building your own dashboard panel

---

## Credits
Built on top of the awesome open-source work in [`brianschrameck/arlo-cam-api`](https://github.com/brianschrameck/arlo-cam-api), [`Meatballs1/arlo-cam-api`](https://github.com/Meatballs1/arlo-cam-api), [`NorthernMan54/unifi-cam-proxy-kinda`](https://github.com/NorthernMan54/unifi-cam-proxy-kinda), [`bluenviron/mediamtx`](https://github.com/bluenviron/mediamtx), and [`AlexxIT/go2rtc`](https://github.com/AlexxIT/go2rtc).
