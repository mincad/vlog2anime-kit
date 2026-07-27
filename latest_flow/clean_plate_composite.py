#!/usr/bin/env python3
"""Composite a MatAnyone2 character over a masked LTX clean plate donor."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import cv2
import numpy as np


def probe(path: Path) -> dict:
    raw = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=width,height,nb_read_frames,r_frame_rate",
        "-of", "json", str(path),
    ], text=True)
    s = json.loads(raw)["streams"][0]
    n, d = (float(x) for x in s["r_frame_rate"].split("/"))
    return {
        "width": int(s["width"]), "height": int(s["height"]),
        "frames": int(s["nb_read_frames"]), "fps": n / d,
    }


class Reader:
    def __init__(self, path: Path, width: int, height: int):
        self.path = path
        self.width = width
        self.height = height
        self.proc = subprocess.Popen([
            "ffmpeg", "-v", "error", "-i", str(path), "-vf",
            f"scale={width}:{height}:flags=lanczos", "-f", "rawvideo",
            "-pix_fmt", "rgb24", "-",
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read(self) -> np.ndarray | None:
        size = self.width * self.height * 3
        data = self.proc.stdout.read(size) if self.proc.stdout else b""
        if len(data) != size:
            return None
        return np.frombuffer(data, np.uint8).reshape(self.height, self.width, 3)

    def close(self) -> None:
        if self.proc.stdout:
            self.proc.stdout.close()
        self.proc.wait()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", type=Path, required=True)
    ap.add_argument("--plate", type=Path, required=True)
    ap.add_argument("--character", type=Path, required=True,
                    help="SCAIL full-frame character generation")
    ap.add_argument("--person-matte", type=Path, required=True)
    ap.add_argument("--char-matte", type=Path, required=True,
                    help="MatAnyone2 matte video")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--width", type=int, help="output width; default=plate width")
    ap.add_argument("--height", type=int, help="output height; default=plate height")
    ap.add_argument("--person-expand", type=int, default=16)
    ap.add_argument("--person-feather", type=int, default=16)
    ap.add_argument("--char-expand", type=int, default=0)
    ap.add_argument("--char-feather", type=int, default=2)
    ap.add_argument("--threshold", type=int, default=128)
    a = ap.parse_args()

    target = probe(a.plate)
    if (a.width is None) != (a.height is None):
        raise SystemExit("--width and --height must be specified together")
    width = a.width or target["width"]
    height = a.height or target["height"]
    readers = [Reader(p, width, height) for p in (
        a.real, a.plate, a.character, a.person_matte, a.char_matte,
    )]
    a.output.parent.mkdir(parents=True, exist_ok=True)
    enc = subprocess.Popen([
        "ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", f"{target['fps']:.8f}", "-i", "-",
        "-an", "-c:v", "libx264", "-crf", "12", "-preset", "slow",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(a.output),
    ], stdin=subprocess.PIPE)
    kernel = np.ones((3, 3), np.uint8)
    done = 0
    try:
        while True:
            frames = [r.read() for r in readers]
            if any(f is None for f in frames):
                break
            real, plate, char, person_rgb, char_rgb = frames
            person = (cv2.cvtColor(person_rgb, cv2.COLOR_RGB2GRAY) >= a.threshold).astype(np.uint8)
            if a.person_expand > 0:
                person = cv2.dilate(person, kernel, iterations=a.person_expand)
            if a.person_feather > 0:
                k = 2 * a.person_feather + 1
                soft = cv2.GaussianBlur(person.astype(np.float32), (k, k), 0)
                person_alpha = np.maximum(person, soft)[..., None]
            else:
                person_alpha = person[..., None].astype(np.float32)

            char_alpha = cv2.cvtColor(char_rgb, cv2.COLOR_RGB2GRAY).astype(np.float32) / 255.0
            if a.char_expand > 0:
                char_alpha = cv2.dilate(char_alpha, kernel, iterations=a.char_expand)
            elif a.char_expand < 0:
                char_alpha = cv2.erode(char_alpha, kernel, iterations=-a.char_expand)
            if a.char_feather > 0:
                k = 2 * a.char_feather + 1
                char_alpha = cv2.GaussianBlur(char_alpha, (k, k), 0)
            char_alpha = np.clip(char_alpha, 0.0, 1.0)[..., None]

            base = real.astype(np.float32) * (1.0 - person_alpha) + plate * person_alpha
            out = base * (1.0 - char_alpha) + char * char_alpha
            enc.stdin.write(np.clip(out, 0, 255).astype(np.uint8).tobytes())
            done += 1
    finally:
        for reader in readers:
            reader.close()
        if enc.stdin:
            enc.stdin.close()
        rc = enc.wait()
    if rc:
        raise SystemExit(f"ffmpeg encoder failed: {rc}")
    if done != target["frames"]:
        raise SystemExit(f"frame mismatch: plate={target['frames']} composite={done}")
    print(f"wrote {a.output} ({done} frames, {width}x{height}, {target['fps']:.3f}fps)")


if __name__ == "__main__":
    main()
