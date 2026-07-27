#!/usr/bin/env python3
"""Export AE-ready character RGBA and an opaque clean background."""

from __future__ import annotations

import argparse
import json
import os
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
    stream = json.loads(raw)["streams"][0]
    n, d = (float(x) for x in stream["r_frame_rate"].split("/"))
    return {
        "width": int(stream["width"]),
        "height": int(stream["height"]),
        "frames": int(stream["nb_read_frames"]),
        "fps": n / d,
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


def encoder(path: Path, width: int, height: int, fps: float) -> subprocess.Popen:
    path.parent.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen([
        "ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgba",
        "-s", f"{width}x{height}", "-r", f"{fps:.8f}", "-i", "-", "-an",
        "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
        "-vendor", "apl0", str(path),
    ], stdin=subprocess.PIPE)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--character", type=Path, required=True,
                    help="final pre-PostFX composite used for character RGB")
    ap.add_argument("--char-matte", type=Path, required=True)
    ap.add_argument("--foreground-output", type=Path, required=True)
    ap.add_argument("--real", type=Path)
    ap.add_argument("--plate", type=Path)
    ap.add_argument("--person-matte", type=Path)
    ap.add_argument("--background-output", type=Path)
    ap.add_argument("--person-expand", type=int, default=16)
    ap.add_argument("--person-feather", type=int, default=16)
    ap.add_argument("--char-expand", type=int, default=-1)
    ap.add_argument("--char-feather", type=int, default=1)
    ap.add_argument("--threshold", type=int, default=128)
    a = ap.parse_args()

    bg_args = (a.real, a.plate, a.person_matte, a.background_output)
    if any(bg_args) and not all(bg_args):
        raise SystemExit("background export requires --real, --plate, --person-matte and --background-output")

    target = probe(a.character)
    width, height = target["width"], target["height"]
    reader_paths = [a.character, a.char_matte]
    if all(bg_args):
        reader_paths += [a.real, a.plate, a.person_matte]
    readers = [Reader(path, width, height) for path in reader_paths]

    fg_tmp = a.foreground_output.with_suffix(a.foreground_output.suffix + ".tmp.mov")
    bg_tmp = (a.background_output.with_suffix(a.background_output.suffix + ".tmp.mov")
              if a.background_output else None)
    fg_enc = encoder(fg_tmp, width, height, target["fps"])
    bg_enc = encoder(bg_tmp, width, height, target["fps"]) if bg_tmp else None
    kernel = np.ones((3, 3), np.uint8)
    done = 0
    try:
        while done < target["frames"]:
            frames = [reader.read() for reader in readers]
            if any(frame is None for frame in frames):
                break
            char, char_rgb = frames[:2]
            char_alpha = cv2.cvtColor(char_rgb, cv2.COLOR_RGB2GRAY)
            if a.char_expand > 0:
                char_alpha = cv2.dilate(char_alpha, kernel, iterations=a.char_expand)
            elif a.char_expand < 0:
                char_alpha = cv2.erode(char_alpha, kernel, iterations=-a.char_expand)
            if a.char_feather > 0:
                k = 2 * a.char_feather + 1
                char_alpha = cv2.GaussianBlur(char_alpha, (k, k), 0)
            fg_rgba = np.dstack((char, char_alpha))
            if not fg_enc.stdin:
                raise BrokenPipeError("foreground encoder stdin closed")
            fg_enc.stdin.write(fg_rgba.tobytes())

            if bg_enc:
                real, plate, person_rgb = frames[2:]
                person = (cv2.cvtColor(person_rgb, cv2.COLOR_RGB2GRAY) >= a.threshold).astype(np.uint8)
                if a.person_expand > 0:
                    person = cv2.dilate(person, kernel, iterations=a.person_expand)
                if a.person_feather > 0:
                    k = 2 * a.person_feather + 1
                    soft = cv2.GaussianBlur(person.astype(np.float32), (k, k), 0)
                    person_alpha = np.maximum(person, soft)[..., None]
                else:
                    person_alpha = person[..., None].astype(np.float32)
                background = real.astype(np.float32) * (1.0 - person_alpha) + plate * person_alpha
                bg_rgba = np.dstack((np.clip(background, 0, 255).astype(np.uint8),
                                     np.full((height, width), 255, np.uint8)))
                if not bg_enc.stdin:
                    raise BrokenPipeError("background encoder stdin closed")
                bg_enc.stdin.write(bg_rgba.tobytes())
            done += 1
    finally:
        for reader in readers:
            reader.close()
        encoders = [fg_enc] + ([bg_enc] if bg_enc else [])
        for enc in encoders:
            if enc and enc.stdin:
                enc.stdin.close()
        return_codes = [enc.wait() for enc in encoders if enc]

    if any(return_codes):
        raise SystemExit(f"ProRes encoder failed: {return_codes}")
    if done != target["frames"]:
        raise SystemExit(f"frame mismatch: expected={target['frames']} exported={done}")
    os.replace(fg_tmp, a.foreground_output)
    if bg_tmp and a.background_output:
        os.replace(bg_tmp, a.background_output)
    print(
        f"wrote {a.foreground_output}"
        + (f" and {a.background_output}" if a.background_output else "")
        + f" ({done} frames, {width}x{height}, {target['fps']:.3f}fps)"
    )


if __name__ == "__main__":
    main()
