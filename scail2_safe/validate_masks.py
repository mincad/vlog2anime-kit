#!/usr/bin/env python3
"""Verify that the final safety mask fully covers the source-person mask."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path


def probe(path: Path) -> tuple[int, int, int]:
    raw = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=width,height,nb_read_frames", "-of", "json", str(path),
    ], text=True)
    stream = json.loads(raw)["streams"][0]
    return int(stream["width"]), int(stream["height"]), int(stream["nb_read_frames"])


def decode_gray(path: Path) -> bytes:
    return subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(path),
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--person-matte", type=Path, required=True)
    parser.add_argument("--safety-matte", type=Path, required=True)
    parser.add_argument("--person-threshold", type=int, default=200)
    parser.add_argument("--safety-threshold", type=int, default=128)
    parser.add_argument("--max-leak-ratio", type=float, default=0.0001)
    args = parser.parse_args()

    width, height, expected_frames = probe(args.person_matte)
    safety_width, safety_height, safety_frames = probe(args.safety_matte)
    if (width, height) != (safety_width, safety_height):
        raise SystemExit("mask dimensions differ")
    person = decode_gray(args.person_matte)
    safety = decode_gray(args.safety_matte)
    frame_bytes = width * height
    frames = min(len(person), len(safety)) // frame_bytes
    if frames != min(expected_frames, safety_frames):
        raise SystemExit("decoded mask frame count mismatch")

    person_pixels = 0
    leak_pixels = 0
    empty_frames = 0
    for index in range(frames):
        start = index * frame_bytes
        end = start + frame_bytes
        area = 0
        for person_value, safety_value in zip(person[start:end], safety[start:end]):
            if person_value >= args.person_threshold:
                area += 1
                if safety_value < args.safety_threshold:
                    leak_pixels += 1
        person_pixels += area
        empty_frames += area == 0

    if person_pixels == 0:
        raise SystemExit("source-person mask is empty")
    leak_ratio = leak_pixels / person_pixels
    report = {
        "frames": frames,
        "width": width,
        "height": height,
        "source_person_pixels": person_pixels,
        "protection_leak_pixels": leak_pixels,
        "protection_leak_ratio": leak_ratio,
        "empty_person_frames": empty_frames,
        "passed": leak_ratio <= args.max_leak_ratio,
    }
    print(json.dumps(report, indent=2))
    if not report["passed"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
