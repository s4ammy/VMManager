#!/usr/bin/env python3
"""Exercise a live Smooth Console relay and fail on transport regressions."""

from __future__ import annotations

import argparse
import json
import time

import libvirt

from vmmanager.console.ivshmem import (
    INPUT_MODE,
    INPUT_PING,
    FrameMapping,
    pack_input_message,
)


def _send(stream, packet: bytes) -> None:
    view = memoryview(packet)
    while view:
        sent = stream.send(bytes(view))
        if sent == -2:
            time.sleep(0.002)
            continue
        if sent <= 0:
            raise RuntimeError("control channel closed during soak")
        view = view[sent:]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("uuid")
    parser.add_argument("path")
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--refresh", type=float, default=144.0)
    parser.add_argument("--max-gap-ms", type=float, default=2500.0)
    args = parser.parse_args()

    mapping = FrameMapping(args.path)
    conn = libvirt.open("qemu:///system")
    domain = conn.lookupByUUIDString(args.uuid)
    stream = conn.newStream(libvirt.VIR_STREAM_NONBLOCK)
    domain.openChannel("org.vmmanager.display.0", stream, 0)
    _send(
        stream,
        pack_input_message(
            INPUT_MODE,
            args.width,
            args.height,
            round(args.refresh * 1000),
            1,
        ),
    )

    started = time.monotonic()
    deadline = started + args.seconds
    next_ping = started
    last_changed = started
    longest_gap = 0.0
    first = previous = mapping.header()
    generations = {first.generation}
    regressions = 0
    try:
        while time.monotonic() < deadline:
            now = time.monotonic()
            if now >= next_ping:
                _send(stream, pack_input_message(INPUT_PING))
                next_ping = now + 0.5
            header = mapping.header()
            generations.add(header.generation)
            if header.frame_sequence < previous.frame_sequence:
                regressions += 1
            if header.frame_sequence != previous.frame_sequence:
                longest_gap = max(longest_gap, now - last_changed)
                last_changed = now
            previous = header
            time.sleep(0.002)
        longest_gap = max(longest_gap, time.monotonic() - last_changed)
    finally:
        stream.abort()
        conn.close()
        mapping.close()

    elapsed = time.monotonic() - started
    frames = max(0, previous.frame_sequence - first.frame_sequence)
    report = {
        "seconds": round(elapsed, 3),
        "frames": frames,
        "fps": round(frames / elapsed, 3),
        "targetFps": previous.refresh_rate,
        "longestFrameGapMs": round(longest_gap * 1000, 3),
        "guestDroppedStart": first.dropped_frames,
        "guestDroppedEnd": previous.dropped_frames,
        "sequenceRegressions": regressions,
        "generations": sorted(generations),
        "resolution": f"{previous.width}x{previous.height}",
    }
    print(json.dumps(report, indent=2))
    failed = (
        frames == 0
        or regressions != 0
        or previous.dropped_frames != first.dropped_frames
        or longest_gap * 1000 > args.max_gap_ms
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
