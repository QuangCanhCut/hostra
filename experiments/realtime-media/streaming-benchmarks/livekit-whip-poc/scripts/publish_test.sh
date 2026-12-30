#!/usr/bin/env bash
set -euo pipefail

AUDIO_FILE="${1:-}"
if [[ -z "$AUDIO_FILE" || ! -f "$AUDIO_FILE" ]]; then
  echo "Usage: WHIP_ENDPOINT=https://... $0 /path/to/tts-audio.wav" >&2
  exit 2
fi
: "${WHIP_ENDPOINT:?Set WHIP_ENDPOINT from create_ingress.py}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bash "$SCRIPT_DIR/check_gstreamer.sh"

if gst-inspect-1.0 x264enc >/dev/null 2>&1; then
  VIDEO_ENCODER="x264enc speed-preset=ultrafast tune=zerolatency bitrate=1800 key-int-max=50"
else
  VIDEO_ENCODER="openh264enc bitrate=1800000"
fi

if gst-inspect-1.0 rtpopuspay2 >/dev/null 2>&1; then
  OPUS_PAY="rtpopuspay2"
else
  OPUS_PAY="rtpopuspay"
fi

# gst-launch parses the pipeline string; the WHIP endpoint is passed as a quoted
# property to avoid shell word splitting. Audio is decoded and re-encoded to Opus.
gst-launch-1.0 -e \
  whipsink name=whip whip-endpoint="$WHIP_ENDPOINT" \
  filesrc location="$AUDIO_FILE" ! decodebin ! audioconvert ! audioresample ! \
    audio/x-raw,rate=48000,channels=2 ! opusenc bitrate=96000 ! "$OPUS_PAY" ! \
    'application/x-rtp,media=audio,encoding-name=OPUS,payload=96,clock-rate=48000,encoding-params=(string)2' ! whip.sink_0 \
  videotestsrc is-live=true pattern=ball ! video/x-raw,width=1280,height=720,framerate=25/1 ! \
    videoconvert ! $VIDEO_ENCODER ! h264parse ! rtph264pay config-interval=1 pt=97 ! \
    'application/x-rtp,media=video,encoding-name=H264,payload=97,clock-rate=90000' ! whip.sink_1
