#!/usr/bin/env python3
"""SAM3 residual-human check for a generated clean plate."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
import urllib.request
from pathlib import Path


COMFY_INPUT = Path.home() / "ComfyUI" / "input"


def post(url: str, payload: dict) -> dict:
    req = urllib.request.Request(
        url, json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True, help="ComfyUI input/ relative name")
    ap.add_argument("--frames", type=int, default=49)
    ap.add_argument("--width", type=int, default=1024)
    ap.add_argument("--height", type=int, default=576)
    ap.add_argument("--text", default="human person")
    ap.add_argument("--threshold", type=float, default=0.35)
    ap.add_argument("--prefix", default="video/cleanplate_qc")
    ap.add_argument("--server", default="http://127.0.0.1:8189")
    ap.add_argument("--report", type=Path)
    ap.add_argument("--output-dir", type=Path,
                    default=Path.home() / "ComfyUI" / "output")
    a = ap.parse_args()
    if not (COMFY_INPUT / a.video).exists():
        raise FileNotFoundError(COMFY_INPUT / a.video)

    g: dict[str, dict] = {}

    def node(nid: str, class_type: str, **inputs) -> None:
        g[nid] = {"class_type": class_type, "inputs": inputs}

    node("video", "LoadVideo", file=a.video)
    node("frames", "GetVideoComponents", video=["video", 0])
    node("cut", "ImageFromBatch", image=["frames", 0], batch_index=0, length=a.frames)
    node("scale", "ImageScale", image=["cut", 0], upscale_method="area",
         width=a.width, height=a.height, crop="disabled")
    node("sam", "CheckpointLoaderSimple", ckpt_name="sam3.1_multiplex_fp16.safetensors")
    node("text", "CLIPTextEncode", clip=["sam", 1], text=a.text)
    node("track", "SAM3_VideoTrack", model=["sam", 0], images=["scale", 0],
         conditioning=["text", 0], detection_threshold=a.threshold,
         max_objects=4, detect_interval=1)
    node("mask", "SAM3_TrackToMask", track_data=["track", 0], object_indices="")
    node("mask_img", "MaskToImage", mask=["mask", 0])
    node("mask_video", "CreateVideo", images=["mask_img", 0], fps=16)
    node("save", "SaveVideo", video=["mask_video", 0], filename_prefix=a.prefix,
         format="auto", codec="auto")
    result = post(a.server + "/prompt", {"prompt": g})
    pid = result.get("prompt_id")
    if not pid:
        raise RuntimeError(result)
    while True:
        time.sleep(5)
        hist = json.loads(urllib.request.urlopen(
            f"{a.server}/history/{pid}", timeout=30
        ).read())
        if pid not in hist:
            continue
        entry = hist[pid]
        status = entry.get("status", {})
        if status.get("status_str") == "error":
            raise RuntimeError(status.get("messages"))
        videos = entry.get("outputs", {}).get("save", {}).get("videos", [])
        if not videos:
            # SaveVideo API versions expose the same item under images/gifs/video.
            output = entry.get("outputs", {}).get("save", {})
            videos = sum((output.get(k, []) or [] for k in ("images", "gifs", "video")), [])
        if not videos:
            raise RuntimeError("mask output not found in history")
        item = videos[0]
        mask_path = a.output_dir / item.get("subfolder", "") / item["filename"]
        raw = subprocess.check_output([
            "ffmpeg", "-v", "error", "-i", str(mask_path), "-f", "rawvideo",
            "-pix_fmt", "gray", "-",
        ])
        detected = sum(v >= 128 for v in raw)
        report = {
            "frames": len(raw) // (a.width * a.height),
            "detected_human_pixels": detected,
            "detected_ratio": detected / max(1, len(raw)),
            "mask": str(mask_path),
            "threshold": a.threshold,
        }
        if a.report:
            a.report.parent.mkdir(parents=True, exist_ok=True)
            a.report.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))
        return


if __name__ == "__main__":
    main()
