#!/usr/bin/env python3
"""Call HOSTRA TTS Core and persist the returned audio artifact.

The response contract is intentionally explicit/configurable because the current
TTS Core deployment is not present in this repository. Supported responses:
- direct audio bytes with audio/* Content-Type
- JSON with audio_base64 (optionally data: URI prefixed)
- JSON with audio_url (downloaded relative to the TTS Core base URL)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path
from urllib.parse import urljoin

import requests
from dotenv import load_dotenv


def main() -> int:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--text", default=os.getenv("TTS_TEXT", "Xin chào từ HOSTRA AI."))
    parser.add_argument("--voice-id", default=os.getenv("TTS_VOICE_ID", "vi_female_hoaimy"))
    args = parser.parse_args()

    base = os.getenv("TTS_CORE_BASE_URL", "").rstrip("/") + "/"
    path = os.getenv("TTS_CORE_SYNTHESIZE_PATH", "/api/tts/synthesize").lstrip("/")
    if not base.strip("/"):
        print("TTS_CORE_BASE_URL is required.", file=sys.stderr)
        return 2

    headers = {"Accept": "audio/*, application/json"}
    api_key = os.getenv("TTS_CORE_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    response = requests.post(
        urljoin(base, path),
        json={"text": args.text, "voice_id": args.voice_id},
        headers=headers,
        timeout=(10, 120),
    )
    response.raise_for_status()

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    content_type = response.headers.get("Content-Type", "").lower()

    if content_type.startswith("audio/"):
        output.write_bytes(response.content)
    else:
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"TTS Core returned unsupported content type: {content_type or 'unknown'}"
            ) from exc

        encoded = payload.get("audio_base64")
        audio_url = payload.get("audio_url")
        if encoded:
            if encoded.startswith("data:") and "," in encoded:
                encoded = encoded.split(",", 1)[1]
            output.write_bytes(base64.b64decode(encoded))
        elif audio_url:
            audio_response = requests.get(
                urljoin(base, audio_url),
                headers=headers,
                timeout=(10, 120),
            )
            audio_response.raise_for_status()
            output.write_bytes(audio_response.content)
        else:
            raise RuntimeError(
                "Unsupported TTS JSON response. Expected audio_base64 or audio_url. "
                f"Received keys: {sorted(payload.keys())}"
            )

    if not output.exists() or output.stat().st_size == 0:
        raise RuntimeError("TTS Core produced an empty audio artifact.")

    print(f"Audio saved: {output} ({output.stat().st_size} bytes)")
    print("If the file is not WAV, transcode it to 48 kHz stereo PCM with FFmpeg.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"TTS synthesis failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
