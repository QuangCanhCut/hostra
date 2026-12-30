#!/usr/bin/env python3
"""Create a short-lived viewer JWT for a private P01 room."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from dotenv import load_dotenv
from livekit import api


def main() -> int:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    parser = argparse.ArgumentParser()
    parser.add_argument("--room", default="hostra-p01-test")
    parser.add_argument("--identity", default="hostra-p01-viewer")
    parser.add_argument("--ttl", type=int, default=1800, help="Token lifetime in seconds")
    args = parser.parse_args()

    required = ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        print(f"Missing environment variables: {', '.join(missing)}", file=sys.stderr)
        return 2

    token = (
        api.AccessToken(os.environ["LIVEKIT_API_KEY"], os.environ["LIVEKIT_API_SECRET"])
        .with_identity(args.identity)
        .with_name("HOSTRA P01 Viewer")
        .with_ttl(args.ttl)
        .with_grants(api.VideoGrants(room_join=True, room=args.room))
    )
    print(token.to_jwt())
    print(f"Token expires in {args.ttl} seconds.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
