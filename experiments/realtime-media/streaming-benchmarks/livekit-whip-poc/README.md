# HOSTRA AI — LiveKit WHIP POC (P01)

Status: **EXPERIMENT / NOT VALIDATED**  
Target: Google Colab T4 for the later MuseTalk stage; LiveKit Cloud for WebRTC distribution.

## Scope

P01 proves the media transport independently of MuseTalk:

`TTS Core audio file + test video → GStreamer RTP → WHIP → LiveKit Cloud → browser viewer`

MuseTalk is deliberately not changed or imported in P01. P02 will replace the test-video source with the MuseTalk output adapter. The TTS Core HTTP contract must be confirmed against the deployed TTS Core before claiming end-to-end TTS integration; this POC adapter accepts configurable endpoint/response formats.

## Repository layout

- `scripts/create_ingress.py`: create a LiveKit Cloud WHIP ingress and print the WHIP endpoint.
- `scripts/create_viewer_token.py`: create a short-lived viewer token.
- `scripts/tts_to_wav.py`: request speech from the configured TTS Core and save a WAV file.
- `scripts/check_gstreamer.sh`: verify required GStreamer elements.
- `scripts/publish_test.sh`: publish test video + TTS audio through WHIP.
- `viewer/index.html`: browser viewer for the LiveKit room.

## 1. Create the Colab runtime

Use a Colab notebook with **GPU T4**. Confirm:

```bash
nvidia-smi
python --version
```

Install Python dependencies:

```bash
python -m pip install -r experiments/realtime-media/streaming-benchmarks/livekit-whip-poc/requirements.txt
```

Install GStreamer tools/plugins (Ubuntu/Colab):

```bash
sudo apt-get update
sudo apt-get install -y \
  gstreamer1.0-tools gstreamer1.0-plugins-base \
  gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
  gstreamer1.0-plugins-ugly gstreamer1.0-libav
```

Then run the plugin check:

```bash
bash experiments/realtime-media/streaming-benchmarks/livekit-whip-poc/scripts/check_gstreamer.sh
```

Required elements: `whipsink`, `x264enc` (or `openh264enc`), `rtph264pay`, `opusenc`, `rtpopuspay` or `rtpopuspay2`. Some Colab images may not include `whipsink`; do not proceed until it is available. The official LiveKit GStreamer image is an alternative for a non-Colab smoke test, but it is not a drop-in replacement for the Colab MuseTalk runtime.

## 2. Configure secrets

Copy `.env.example` to `.env` in this directory and fill values locally / in Colab Secrets. Never commit `.env`.

Required LiveKit values:
- `LIVEKIT_URL`: LiveKit Cloud server URL, e.g. `wss://<project>.livekit.cloud`.
- `LIVEKIT_API_KEY`
- `LIVEKIT_API_SECRET`

Required TTS values:
- `TTS_CORE_BASE_URL`: reachable base URL for the existing TTS Core.
- `TTS_CORE_API_KEY`: optional API key.
- `TTS_CORE_SYNTHESIZE_PATH`: defaults to `/api/tts/synthesize`.
- `TTS_TEXT` and `TTS_VOICE_ID`: test utterance and voice.

The TTS adapter sends JSON `{ "text": ..., "voice_id": ... }`. It accepts either a direct audio response (audio/wav or audio/mpeg) or JSON containing `audio_base64` / `audio_url`. Confirm these fields against the actual TTS Core response before using it as a stable contract. If the current service returns a local-only file path, add a service-side download endpoint rather than assuming that path is accessible from Colab.

## 3. Generate speech from TTS Core

```bash
set -a
source experiments/realtime-media/streaming-benchmarks/livekit-whip-poc/.env
set +a

python experiments/realtime-media/streaming-benchmarks/livekit-whip-poc/scripts/tts_to_wav.py \
  --output /content/hostra_tts.wav
```

The script normalizes the returned audio to WAV using Python's standard library only when the response is already WAV. For MP3/other formats, install FFmpeg and use `ffmpeg -i input -ar 48000 -ac 2 output.wav` before publishing.

## 4. Create a LiveKit WHIP ingress

```bash
python experiments/realtime-media/streaming-benchmarks/livekit-whip-poc/scripts/create_ingress.py \
  --room hostra-p01-test
```

Copy the printed `WHIP_ENDPOINT` into your environment. LiveKit Cloud provides Ingress; no self-hosted Ingress service is required. The script creates a WHIP input with transcoding disabled because the publisher sends H.264 + Opus RTP.

## 5. Create a browser viewer token

```bash
python experiments/realtime-media/streaming-benchmarks/livekit-whip-poc/scripts/create_viewer_token.py \
  --room hostra-p01-test
```

Open `viewer/index.html` from a local static server (not file://), paste:
- LiveKit URL (convert `wss://...` to `https://...` only if your SDK client expects the websocket URL? **Use the exact LiveKit URL returned in the project settings**, normally `wss://...`).
- Viewer JWT printed by the script.

For a quick local server:

```bash
cd experiments/realtime-media/streaming-benchmarks/livekit-whip-poc/viewer
python -m http.server 8080
```

Open `http://localhost:8080`.

## 6. Publish test media

Set `WHIP_ENDPOINT` to the endpoint returned by `create_ingress.py`, then:

```bash
bash experiments/realtime-media/streaming-benchmarks/livekit-whip-poc/scripts/publish_test.sh \
  /content/hostra_tts.wav
```

The publisher uses a test video source and the TTS Core audio file. This isolates audio/transport from MuseTalk. The script prefers x264enc and falls back to openh264enc.

## P01 acceptance criteria

- [ ] GStreamer plugin check passes on the selected Colab runtime.
- [ ] LiveKit ingress state reaches publishing.
- [ ] Browser viewer receives both audio and video.
- [ ] 10-minute smoke test completes without publisher crash.
- [ ] Record publisher start, viewer first-frame, viewer first-audio, dropped frames, and reconnects.
- [ ] Confirm TTS request/response against the actual TTS Core service.

Do not label latency targets as achieved until measured at the viewer. Capture P50/P95 in P04 benchmark reports. P01 is only transport validation, not proof of MuseTalk real-time performance.

## Troubleshooting

- `no element "whipsink"`: the GStreamer WHIP client plugin is missing. Verify `gst-inspect-1.0 whipsink`; install a GStreamer build that includes the `webrtchttp` plugin. Do not silently switch to RTMP because WHIP is the selected transport.
- `401/403`: recreate ingress and check LiveKit project API credentials. Do not expose API secret or WHIP endpoint in screenshots/logs.
- Video appears but no sound: verify Opus payload caps and that the TTS file is valid, 48 kHz stereo after conversion.
- Viewer cannot connect: serve the HTML over HTTP(S), use a valid room-join token, and verify the LiveKit URL.
- Colab disconnects: the session is not a production host. Save logs and repeat the endurance test; do not infer 24/7 reliability from Colab.

## Security

- Never commit API keys, ingress stream keys, viewer JWTs, voice samples, face images, or customer media.
- Use a private test room and short-lived viewer tokens.
- Only use voice assets with explicit synthesis rights/consent.
