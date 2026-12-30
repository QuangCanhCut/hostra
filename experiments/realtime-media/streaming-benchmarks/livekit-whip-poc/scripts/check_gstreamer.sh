#!/usr/bin/env bash
set -euo pipefail

required=(whipsink rtph264pay opusenc)
optional=(x264enc openh264enc rtpopuspay rtpopuspay2)

if ! command -v gst-inspect-1.0 >/dev/null 2>&1; then
  echo "ERROR: gst-inspect-1.0 not found. Install GStreamer first." >&2
  exit 1
fi

failed=0
for element in "${required[@]}"; do
  if gst-inspect-1.0 "$element" >/dev/null 2>&1; then
    echo "OK      $element"
  else
    echo "MISSING $element"
    failed=1
  fi
done

for element in "${optional[@]}"; do
  if gst-inspect-1.0 "$element" >/dev/null 2>&1; then
    echo "FOUND   $element"
  fi
done

if [[ "$failed" -ne 0 ]]; then
  echo "P01 BLOCKED: required WHIP/RTP elements are unavailable." >&2
  exit 2
fi

if ! gst-inspect-1.0 x264enc >/dev/null 2>&1 && ! gst-inspect-1.0 openh264enc >/dev/null 2>&1; then
  echo "P01 BLOCKED: install x264enc or openh264enc." >&2
  exit 3
fi

if ! gst-inspect-1.0 rtpopuspay >/dev/null 2>&1 && ! gst-inspect-1.0 rtpopuspay2 >/dev/null 2>&1; then
  echo "P01 BLOCKED: install rtpopuspay or rtpopuspay2." >&2
  exit 4
fi

echo "GStreamer P01 prerequisites are present."
