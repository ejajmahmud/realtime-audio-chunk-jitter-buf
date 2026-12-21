"""CLI entrypoint for Realtime Audio Chunk Jitter Buf."""
import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from .core import (
    AudioPacket,
    JitterBufferError,
    JitterConfig,
    packets_from_dicts,
    simulate_jitter_buffer,
)


def _demo_packets() -> List[AudioPacket]:
    return [
        AudioPacket(0, timestamp_ms=0.0, arrival_ms=8.0),
        AudioPacket(2, timestamp_ms=40.0, arrival_ms=45.0),
        AudioPacket(1, timestamp_ms=20.0, arrival_ms=47.0),
        AudioPacket(4, timestamp_ms=80.0, arrival_ms=90.0),
        AudioPacket(5, timestamp_ms=100.0, arrival_ms=112.0),
    ]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Simulate adaptive PCM audio chunk jitter buffering")
    parser.add_argument("--demo", action="store_true", help="Run built-in jitter buffer demo")
    parser.add_argument("--input", type=str, help="Path to JSON input containing packets and optional config")
    args = parser.parse_args(argv)

    if not args.demo and not args.input:
        parser.error("Provide either --demo or --input <json>")

    try:
        if args.demo:
            packets = _demo_packets()
            config = JitterConfig(frame_duration_ms=20, initial_depth_frames=2)
        else:
            raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
            packets = packets_from_dicts(raw.get("packets", []))
            config = JitterConfig(**raw.get("config", {}))

        telemetry = simulate_jitter_buffer(packets, config)
        print(json.dumps(telemetry.to_dict(), indent=2))
        return 0
    except (OSError, json.JSONDecodeError, KeyError, TypeError, JitterBufferError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
