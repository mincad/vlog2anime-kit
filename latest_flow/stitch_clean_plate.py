#!/usr/bin/env python3
"""Join frame-aligned Clean Plate chunks with a short linear overlap blend."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import cv2
import numpy as np


def read_video(path: Path) -> tuple[list[np.ndarray], float]:
    cap = cv2.VideoCapture(str(path))
    fps = cap.get(cv2.CAP_PROP_FPS)
    frames: list[np.ndarray] = []
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        frames.append(frame)
    cap.release()
    if not frames:
        raise RuntimeError(f"no frames: {path}")
    return frames, fps


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("inputs", type=Path, nargs="+")
    ap.add_argument("--overlap", type=int, default=3)
    ap.add_argument("--starts", help="global start frames, comma-separated")
    ap.add_argument("--frames", type=int, help="crop final output to this length")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--crf", type=int, default=10)
    a = ap.parse_args()
    if a.overlap < 1:
        raise SystemExit("overlap must be >= 1")

    chunks: list[list[np.ndarray]] = []
    fps = 0.0
    shape = None
    for path in a.inputs:
        frames, current_fps = read_video(path)
        if len(frames) <= a.overlap:
            raise RuntimeError(f"chunk shorter than overlap: {path}")
        if shape is None:
            shape, fps = frames[0].shape, current_fps
        if frames[0].shape != shape or abs(current_fps - fps) > 0.01:
            raise RuntimeError(f"chunk format mismatch: {path}")
        chunks.append(frames)

    if a.starts:
        starts = [int(x) for x in a.starts.split(",")]
        if len(starts) != len(chunks) or starts[0] != 0 or starts != sorted(starts):
            raise SystemExit("--starts must be sorted, start at 0, and match inputs")
        output = list(chunks[0])
        for start, chunk in zip(starts[1:], chunks[1:]):
            overlap = len(output) - start
            if overlap < 1 or overlap >= len(chunk):
                raise RuntimeError(f"invalid overlap at start {start}: {overlap}")
            for i in range(overlap):
                alpha = (i + 1) / (overlap + 1)
                output[start + i] = cv2.addWeighted(
                    output[start + i], 1.0 - alpha, chunk[i], alpha, 0.0
                )
            output.extend(chunk[overlap:])
    else:
        output = list(chunks[0])
        for chunk in chunks[1:]:
            for i in range(a.overlap):
                alpha = (i + 1) / (a.overlap + 1)
                output[-a.overlap + i] = cv2.addWeighted(
                    output[-a.overlap + i], 1.0 - alpha, chunk[i], alpha, 0.0
                )
            output.extend(chunk[a.overlap:])
    if a.frames is not None:
        if len(output) < a.frames:
            raise RuntimeError(f"stitched output too short: {len(output)} < {a.frames}")
        output = output[:a.frames]

    height, width = shape[:2]
    a.output.parent.mkdir(parents=True, exist_ok=True)
    enc = subprocess.Popen([
        "ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{width}x{height}", "-r", f"{fps:.8f}", "-i", "-", "-an",
        "-c:v", "libx264", "-crf", str(a.crf), "-preset", "slow",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(a.output),
    ], stdin=subprocess.PIPE)
    if not enc.stdin:
        raise RuntimeError("ffmpeg stdin unavailable")
    for frame in output:
        enc.stdin.write(frame.tobytes())
    enc.stdin.close()
    rc = enc.wait()
    if rc:
        raise SystemExit(f"ffmpeg failed: {rc}")
    print(f"wrote {a.output} ({len(output)} frames)")


if __name__ == "__main__":
    main()
