#!/usr/bin/env python3
"""Gate generated character mattes by source-person frame presence.

Wan Animate can keep drawing the reference character while the source person is
fully outside the frame.  This script keeps the spatial MatAnyone2 matte intact
when a source person is present, but zeroes the whole frame when absent.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

import numpy as np


def probe(path: Path) -> dict:
    raw = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=width,height,nb_read_frames,r_frame_rate",
        "-of", "json", str(path),
    ], text=True)
    stream = json.loads(raw)["streams"][0]
    n, d = (float(x) for x in stream["r_frame_rate"].split("/"))
    return {
        "width": int(stream["width"]),
        "height": int(stream["height"]),
        "frames": int(stream["nb_read_frames"]),
        "fps": n / d,
    }


class Reader:
    def __init__(self, path: Path, width: int, height: int, pix_fmt: str):
        self.pix_fmt = pix_fmt
        self.channels = 1 if pix_fmt == "gray" else 3
        self.size = width * height * self.channels
        self.shape = ((height, width) if self.channels == 1
                      else (height, width, self.channels))
        self.proc = subprocess.Popen([
            "ffmpeg", "-v", "error", "-i", str(path),
            "-vf", f"scale={width}:{height}:flags=lanczos",
            "-f", "rawvideo", "-pix_fmt", pix_fmt, "-",
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read(self) -> np.ndarray | None:
        data = self.proc.stdout.read(self.size) if self.proc.stdout else b""
        if len(data) != self.size:
            return None
        return np.frombuffer(data, np.uint8).reshape(self.shape)

    def close(self) -> None:
        if self.proc.stdout:
            self.proc.stdout.close()
        self.proc.wait()


class Encoder:
    def __init__(
        self, output: Path, width: int, height: int, fps: float, pix_fmt: str,
    ):
        output.parent.mkdir(parents=True, exist_ok=True)
        self.output = output
        self.temp = output.with_suffix(output.suffix + ".tmp.mp4")
        self.proc = subprocess.Popen([
            "ffmpeg", "-y", "-v", "error", "-f", "rawvideo",
            "-pix_fmt", pix_fmt, "-s", f"{width}x{height}",
            "-r", f"{fps:.8f}", "-i", "-", "-an", "-c:v", "libx264",
            "-crf", "10", "-preset", "slow", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(self.temp),
        ], stdin=subprocess.PIPE)

    def write(self, frame: np.ndarray) -> None:
        if not self.proc.stdin:
            raise BrokenPipeError("encoder stdin closed")
        self.proc.stdin.write(frame.tobytes())

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        rc = self.proc.wait()
        if rc:
            raise RuntimeError(f"ffmpeg encoder failed: {rc}")
        os.replace(self.temp, self.output)


def smooth_presence(raw: list[bool], max_gap: int, pad: int) -> list[bool]:
    present = raw[:]
    true_indices = [i for i, value in enumerate(raw) if value]
    for left, right in zip(true_indices, true_indices[1:]):
        if right - left - 1 <= max_gap:
            present[left:right + 1] = [True] * (right - left + 1)
    if pad > 0:
        expanded = present[:]
        for i, value in enumerate(present):
            if value:
                lo, hi = max(0, i - pad), min(len(present), i + pad + 1)
                expanded[lo:hi] = [True] * (hi - lo)
        present = expanded
    return present


def remove_short_runs(values: list[bool], min_run: int) -> list[bool]:
    if min_run <= 1:
        return values[:]
    result = values[:]
    start: int | None = None
    for i, value in enumerate(values + [False]):
        if value and start is None:
            start = i
        elif not value and start is not None:
            if i - start < min_run:
                result[start:i] = [False] * (i - start)
            start = None
    return result


def ranges(values: list[bool]) -> list[list[int]]:
    result: list[list[int]] = []
    start: int | None = None
    for i, value in enumerate(values + [False]):
        if value and start is None:
            start = i
        elif not value and start is not None:
            result.append([start, i - 1])
            start = None
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--person-matte", type=Path, required=True)
    ap.add_argument("--char-matte", type=Path, required=True)
    ap.add_argument("--safety-matte", type=Path, required=True)
    ap.add_argument("--char-output", type=Path, required=True)
    ap.add_argument("--safety-output", type=Path, required=True)
    ap.add_argument("--real", type=Path)
    ap.add_argument("--safe-video", type=Path)
    ap.add_argument("--safe-output", type=Path)
    ap.add_argument("--report", type=Path)
    ap.add_argument("--threshold", type=int, default=128)
    ap.add_argument("--min-pixels", type=int, default=0,
                    help="default=max(128, 0.02%% of frame)")
    ap.add_argument("--max-char-person-ratio", type=float, default=2.3,
                    help="reject oversized generated characters; <=0 disables")
    ap.add_argument("--max-gap", type=int, default=8)
    ap.add_argument("--pad", type=int, default=0)
    ap.add_argument("--min-run", type=int, default=8,
                    help="drop shorter accepted runs as detector noise")
    a = ap.parse_args()

    video_args = (a.real, a.safe_video, a.safe_output)
    if any(video_args) and not all(video_args):
        raise SystemExit("safe-video gating requires --real, --safe-video and --safe-output")

    target = probe(a.person_matte)
    width, height = target["width"], target["height"]
    min_pixels = a.min_pixels or max(128, round(width * height * 0.0002))

    person_reader = Reader(a.person_matte, width, height, "gray")
    char_count_reader = Reader(a.char_matte, width, height, "gray")
    pixel_counts: list[int] = []
    char_pixel_counts: list[int] = []
    try:
        for _ in range(target["frames"]):
            person_frame = person_reader.read()
            char_frame = char_count_reader.read()
            if person_frame is None or char_frame is None:
                break
            pixel_counts.append(int(np.count_nonzero(person_frame >= a.threshold)))
            char_pixel_counts.append(int(np.count_nonzero(char_frame >= a.threshold)))
    finally:
        person_reader.close()
        char_count_reader.close()
    if len(pixel_counts) != target["frames"]:
        raise SystemExit(
            f"person matte frame mismatch: expected={target['frames']} got={len(pixel_counts)}"
        )

    raw_person_presence = [count >= min_pixels for count in pixel_counts]
    raw_char_presence = [count >= min_pixels for count in char_pixel_counts]
    if a.max_char_person_ratio > 0:
        scale_ok = [
            char_count <= person_count * a.max_char_person_ratio
            for person_count, char_count in zip(pixel_counts, char_pixel_counts)
        ]
    else:
        scale_ok = [True] * target["frames"]
    raw_presence_before_min_run = [
        person_present and char_present and frame_scale_ok
        for person_present, char_present, frame_scale_ok in zip(
            raw_person_presence, raw_char_presence, scale_ok,
        )
    ]
    gap_closed_presence = smooth_presence(raw_presence_before_min_run, a.max_gap, 0)
    raw_presence = remove_short_runs(gap_closed_presence, a.min_run)
    presence = smooth_presence(raw_presence, 0, a.pad)

    readers = [
        Reader(a.char_matte, width, height, "gray"),
        Reader(a.safety_matte, width, height, "gray"),
    ]
    if all(video_args):
        readers += [
            Reader(a.real, width, height, "rgb24"),
            Reader(a.safe_video, width, height, "rgb24"),
        ]
    encoders = [
        Encoder(a.char_output, width, height, target["fps"], "gray"),
        Encoder(a.safety_output, width, height, target["fps"], "gray"),
    ]
    if a.safe_output:
        encoders.append(Encoder(a.safe_output, width, height, target["fps"], "rgb24"))

    blank = np.zeros((height, width), np.uint8)
    done = 0
    try:
        for i, is_present in enumerate(presence):
            frames = [reader.read() for reader in readers]
            if any(frame is None for frame in frames):
                break
            char, safety = frames[:2]
            encoders[0].write(char if is_present else blank)
            encoders[1].write(safety if is_present else blank)
            if len(encoders) == 3:
                real, safe = frames[2:]
                encoders[2].write(safe if is_present else real)
            done = i + 1
    finally:
        for reader in readers:
            reader.close()
        for encoder in encoders:
            encoder.close()
    if done != target["frames"]:
        raise SystemExit(f"gate frame mismatch: expected={target['frames']} got={done}")

    report = {
        "algorithm": "source_and_char_presence_gap_close_v3",
        "frames": target["frames"],
        "min_pixels": min_pixels,
        "threshold": a.threshold,
        "max_gap": a.max_gap,
        "pad": a.pad,
        "min_run": a.min_run,
        "max_char_person_ratio": a.max_char_person_ratio,
        "person_present_frames_raw": sum(raw_person_presence),
        "char_present_frames_raw": sum(raw_char_presence),
        "scale_accepted_frames_raw": sum(scale_ok),
        "scale_rejected_person_frames": sum(
            person_present and not frame_scale_ok
            for person_present, frame_scale_ok in zip(raw_person_presence, scale_ok)
        ),
        "present_frames_before_min_run": sum(raw_presence_before_min_run),
        "present_frames_gap_closed": sum(gap_closed_presence),
        "present_frames_raw": sum(raw_presence),
        "present_frames_gated": sum(presence),
        "present_ranges": ranges(presence),
        "max_person_pixels": max(pixel_counts, default=0),
        "max_char_pixels": max(char_pixel_counts, default=0),
    }
    if a.report:
        a.report.parent.mkdir(parents=True, exist_ok=True)
        a.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
