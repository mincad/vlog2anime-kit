#!/usr/bin/env python3
"""Generate an arbitrary-length LTX-2.3 clean plate as overlapping 49f chunks."""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path


HERE = Path(__file__).resolve().parent
COMFY_OUTPUT = Path.home() / "ComfyUI" / "output" / "video"
CHUNK_FRAMES = 49
STRIDE = 46


def probe(path: Path) -> dict:
    raw = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=width,height,nb_read_frames,r_frame_rate",
        "-of", "json", str(path),
    ], text=True)
    stream = json.loads(raw)["streams"][0]
    n, d = (float(x) for x in stream["r_frame_rate"].split("/"))
    return {
        "width": int(stream["width"]), "height": int(stream["height"]),
        "frames": int(stream["nb_read_frames"]), "fps": n / d,
    }


def starts_for(frames: int) -> list[int]:
    if frames <= CHUNK_FRAMES:
        return [0]
    starts = list(range(0, frames - CHUNK_FRAMES + 1, STRIDE))
    last = frames - CHUNK_FRAMES
    if starts[-1] != last:
        starts.append(last)
    return starts


def run(cmd: list[str]) -> None:
    print("$ " + " ".join(str(x) for x in cmd), flush=True)
    subprocess.run(cmd, check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--job", required=True)
    ap.add_argument("--width", type=int, required=True)
    ap.add_argument("--height", type=int, required=True)
    ap.add_argument("--seed", type=int, default=421337)
    ap.add_argument("--server", default="http://127.0.0.1:8188")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", a.job):
        raise SystemExit("invalid job")
    if a.width % 32 or a.height % 32:
        raise SystemExit("width/height must be divisible by 32")
    info = probe(a.input)
    starts = starts_for(info["frames"])
    plan = {
        "input": str(a.input), "frames": info["frames"], "fps": info["fps"],
        "width": a.width, "height": a.height, "chunk_frames": CHUNK_FRAMES,
        "starts": starts, "seed": a.seed, "output": str(a.output),
    }
    print(json.dumps(plan, ensure_ascii=False, indent=2), flush=True)
    if a.dry_run:
        return

    chunk_dir = a.work / "clean_plate_chunks"
    chunk_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    for start in starts:
        input_path = chunk_dir / f"input_{start:06d}_49f.mp4"
        output_path = chunk_dir / f"plate_{start:06d}_49f.mp4"
        if not input_path.exists() or probe(input_path)["frames"] != CHUNK_FRAMES:
            available = max(0, min(CHUNK_FRAMES, info["frames"] - start))
            pad = CHUNK_FRAMES - available
            vf = (
                f"trim=start_frame={start}:end_frame={start + available},"
                f"setpts=PTS-STARTPTS,scale={a.width}:{a.height}:flags=lanczos"
            )
            if pad:
                vf += f",tpad=stop_mode=clone:stop={pad}"
            run([
                "ffmpeg", "-y", "-loglevel", "error", "-i", str(a.input),
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                "-filter_complex", f"[0:v]{vf}[v]", "-map", "[v]", "-map", "1:a:0",
                "-frames:v", str(CHUNK_FRAMES), "-t", f"{CHUNK_FRAMES / info['fps']:.8f}",
                "-c:v", "libx264", "-crf", "10", "-preset", "slow",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", str(input_path),
            ])
        if output_path.exists() and probe(output_path)["frames"] == CHUNK_FRAMES:
            print(f"resume: {output_path}", flush=True)
            outputs.append(output_path)
            continue
        prefix = f"cleanplate_{a.job}_c{start:06d}"
        cache_candidates = sorted(
            COMFY_OUTPUT.glob(f"{prefix}_r*_*.mp4"), key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        cached = []
        for candidate in cache_candidates:
            try:
                if probe(candidate)["frames"] == CHUNK_FRAMES:
                    cached.append(candidate)
            except (OSError, subprocess.CalledProcessError, KeyError, ValueError):
                continue
        if cached:
            shutil.copy2(cached[0], output_path)
            print(f"resume from Comfy output: {cached[0]}", flush=True)
            outputs.append(output_path)
            continue
        before = time.time()
        run_prefix = f"{prefix}_r{int(before)}"
        run([
            sys.executable, str(HERE / "clean_plate_ltx.py"),
            "--input", str(input_path), "--width", str(a.width), "--height", str(a.height),
            "--frames", str(CHUNK_FRAMES), "--fps", str(info["fps"]),
            "--seed", str(a.seed), "--prefix", f"video/{run_prefix}", "--server", a.server,
        ])
        candidates = [p for p in COMFY_OUTPUT.glob(f"{run_prefix}_*.mp4")
                      if p.stat().st_mtime >= before - 2]
        if not candidates:
            raise RuntimeError(f"clean plate output not found: {run_prefix}")
        shutil.copy2(max(candidates, key=lambda p: p.stat().st_mtime), output_path)
        outputs.append(output_path)

    a.output.parent.mkdir(parents=True, exist_ok=True)
    run([
        sys.executable, str(HERE / "stitch_clean_plate.py"),
        *(str(p) for p in outputs), "--starts", ",".join(str(x) for x in starts),
        "--frames", str(info["frames"]), "--output", str(a.output),
    ])
    final = probe(a.output)
    if final["frames"] != info["frames"]:
        raise RuntimeError(f"final frame mismatch: {final['frames']} != {info['frames']}")
    plan["result"] = final
    (a.work / "clean_plate_state.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
