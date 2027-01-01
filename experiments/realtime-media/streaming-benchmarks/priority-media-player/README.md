# HOSTRA Priority Media Player — Local MVP

Status: **EXPERIMENT / NOT VALIDATED**. This is a local playout-control PoC, not the production P04 worker and not a LiveKit publisher.

## Behavior

- START scans the media library and starts the default script playlist in natural numeric filename order (01.mp4, 02.mp4, 10.mp4).
- Customer-reply and off-script-reaction clips can be added to a priority queue from the UI.
- The current clip is allowed to finish. Priority clips are selected at the next clip boundary; the script playlist resumes afterward.
- Priority order in this PoC: off-script reaction (30) before customer reply (20), then default script (10). Change PRIORITY in backend/main.py if product policy changes.
- STOP terminates the current GStreamer process. Skip ends the current clip and advances to the next scheduled item.
- playbin handles both video and audio. Each clip is currently launched as a separate GStreamer process, so a small transition gap may occur. Seamless continuous playout, crossfade, playback ACK, LiveKit/WHIP and real AI comment integration are not implemented yet.

## Media folders

Default root: storage/media-library/ at the repository root. Override with HOSTRA_MEDIA_ROOT.

Accepted folder names (case-insensitive):
- 01_customer_reply or customer_reply or trả lời khách hàng
- 02_script or script or theo kịch bản
- 03_off_script_reaction or off_script_reaction or phản ứng ngoài kịch bản

Example:

    storage/media-library/
    ├── 01_customer_reply/
    │   ├── 01.mp4
    │   └── 02.mp4
    ├── 02_script/
    │   ├── 01.mp4
    │   └── 02.mp4
    └── 03_off_script_reaction/
        ├── 01.mp4
        └── 02.mp4

Only mp4, mov, mkv, webm and m4v are scanned. Use numeric prefixes for deterministic ordering.

## Run on macOS

From repository root:

    python3 -m venv .venv-media
    source .venv-media/bin/activate
    python -m pip install -r experiments/realtime-media/streaming-benchmarks/priority-media-player/requirements.txt
    uvicorn --app-dir experiments/realtime-media/streaming-benchmarks/priority-media-player backend.main:app --host 127.0.0.1 --port 8765

Open http://127.0.0.1:8765. Ensure gst-launch-1.0 is available in PATH.

To use a different media directory:

    HOSTRA_MEDIA_ROOT="/absolute/path/to/media-library" uvicorn --app-dir experiments/realtime-media/streaming-benchmarks/priority-media-player backend.main:app --host 127.0.0.1 --port 8765

## API

- GET /api/health
- GET /api/media
- GET /api/playback/status
- POST /api/playback/start
- POST /api/playback/stop
- POST /api/playback/skip
- POST /api/playback/enqueue with JSON {"category":"customer_reply","filename":"01.mp4"} or off_script_reaction.

This local PoC has no authentication and binds to localhost only. Do not expose it to a network or use it with private/customer media on a shared machine without adding authentication and access controls.
