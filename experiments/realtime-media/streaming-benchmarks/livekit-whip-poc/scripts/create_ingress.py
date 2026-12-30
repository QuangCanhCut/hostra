#!/usr/bin/env python3
"""Create a LiveKit Cloud WHIP ingress for the P01 test room."""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import sys

from dotenv import load_dotenv
from livekit import api


async def main() -> int:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")

    parser = argparse.ArgumentParser()
    parser.add_argument("--room", default="hostra-p01-test")
    parser.add_argument("--name", default="hostra-p01-whip")
    args = parser.parse_args()

    required = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        print(f"Missing environment variables: {', '.join(missing)}", file=sys.stderr)
        return 2

    async with api.LiveKitAPI() as lk:
        info = await lk.ingress.create_ingress(
            api.CreateIngressRequest(
                input_type=api.IngressInput.WHIP_INPUT,
                name=args.name,
                room_name=args.room,
                participant_identity="hostra-media-publisher",
                participant_name="HOSTRA Media Publisher",
                enable_transcoding=False,
            )
        )

    base_url = (info.url or "").rstrip("/")
    stream_key = (info.stream_key or "").strip("/")
    if not base_url or not stream_key:
        print(
            "LiveKit created the ingress but did not return both url and stream_key. "
            "Inspect the IngressInfo in the LiveKit console; do not guess the endpoint.",
            file=sys.stderr,
        )
        print(f"ingress_id={info.ingress_id}")
        return 3

    print(f"INGRESS_ID={info.ingress_id}")
    print(f"ROOM_NAME={args.room}")
    print(f"WHIP_ENDPOINT={base_url}/{stream_key}")
    print("Treat WHIP_ENDPOINT as a credential; do not commit or share it publicly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
