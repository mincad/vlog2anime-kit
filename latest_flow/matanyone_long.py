#!/usr/bin/env python3
"""Run MatAnyone2/SAM3 safe compositing as resumable overlapping chunks."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path


HERE = Path(__file__).resolve().parent
COMFY_INPUT = Path.home() / "ComfyUI" / "input"
DEFAULT_OUTPUT_DIR = Path.home() / "ComfyUI" / "output" / "video"
CHUNK_FRAMES = 49
STRIDE = 46
SUFFIXES = ("comp", "person_matte", "safety_matte", "character_matte")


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


def make_chunk(
    source: Path, output: Path, start: int, frames: int, width: int, height: int,
    fps: float,
) -> None:
    if output.exists() and probe(output)["frames"] == CHUNK_FRAMES:
        return
    available = max(0, min(CHUNK_FRAMES, frames - start))
    pad = CHUNK_FRAMES - available
    vf = (
        f"trim=start_frame={start}:end_frame={start + available},"
        f"setpts=PTS-STARTPTS,scale={width}:{height}:flags=lanczos"
    )
    if pad:
        vf += f",tpad=stop_mode=clone:stop={pad}"
    run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(source),
        "-vf", vf, "-frames:v", str(CHUNK_FRAMES), "-an",
        "-r", f"{fps:.8f}", "-c:v", "libx264", "-crf", "10",
        "-preset", "slow", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(output),
    ])


def latest_output(output_dir: Path, pattern: str, after: float) -> Path:
    candidates = [
        path for path in output_dir.glob(pattern)
        if path.stat().st_mtime >= after - 2
    ]
    if not candidates:
        raise RuntimeError(f"MatAnyone chunk output missing: {pattern}")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--character", type=Path, required=True)
    ap.add_argument("--real", type=Path, required=True)
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--job", required=True)
    ap.add_argument("--width", type=int, required=True)
    ap.add_argument("--height", type=int, required=True)
    ap.add_argument("--safe-output", type=Path, required=True)
    ap.add_argument("--person-output", type=Path, required=True)
    ap.add_argument("--safety-output", type=Path, required=True)
    ap.add_argument("--char-output", type=Path, required=True)
    ap.add_argument("--server", default="http://127.0.0.1:8189")
    ap.add_argument("--comfy-input", type=Path, default=COMFY_INPUT)
    ap.add_argument("--comfy-output", type=Path, default=DEFAULT_OUTPUT_DIR)
    ap.add_argument("--sam-model", default="sam3.1_multiplex_fp16.safetensors")
    ap.add_argument("--character-text", default="anime character")
    ap.add_argument("--person-text", default="human person")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", a.job):
        raise SystemExit("invalid job")

    real_info = probe(a.real)
    char_info = probe(a.character)
    frames = min(real_info["frames"], char_info["frames"])
    if frames < 1:
        raise SystemExit("no video frames")
    starts = starts_for(frames)
    outputs = {
        "comp": a.safe_output,
        "person_matte": a.person_output,
        "safety_matte": a.safety_output,
        "character_matte": a.char_output,
    }
    plan = {
        "character": str(a.character), "real": str(a.real),
        "frames": frames, "fps": real_info["fps"],
        "width": a.width, "height": a.height,
        "chunk_frames": CHUNK_FRAMES, "stride": STRIDE, "starts": starts,
        "outputs": {key: str(value) for key, value in outputs.items()},
    }
    print(json.dumps(plan, ensure_ascii=False, indent=2), flush=True)
    if a.dry_run:
        return

    chunk_dir = a.work / "matanyone_chunks"
    chunk_dir.mkdir(parents=True, exist_ok=True)
    chunk_outputs: dict[str, list[Path]] = {suffix: [] for suffix in SUFFIXES}
    for start in starts:
        real_chunk = chunk_dir / f"real_{start:06d}_49f.mp4"
        char_chunk = chunk_dir / f"char_{start:06d}_49f.mp4"
        make_chunk(
            a.real, real_chunk, start, frames, a.width, a.height, real_info["fps"],
        )
        make_chunk(
            a.character, char_chunk, start, frames, a.width, a.height,
            real_info["fps"],
        )
        cached = {
            suffix: chunk_dir / f"{suffix}_{start:06d}_49f.mp4"
            for suffix in SUFFIXES
        }
        if all(
            path.exists() and probe(path)["frames"] == CHUNK_FRAMES
            for path in cached.values()
        ):
            print(f"resume: MatAnyone chunk {start}", flush=True)
            for suffix, path in cached.items():
                chunk_outputs[suffix].append(path)
            continue

        real_name = f"matanyone_{a.job}_real_{start:06d}.mp4"
        char_name = f"matanyone_{a.job}_char_{start:06d}.mp4"
        a.comfy_input.mkdir(parents=True, exist_ok=True)
        shutil.copy2(real_chunk, a.comfy_input / real_name)
        shutil.copy2(char_chunk, a.comfy_input / char_name)
        prefix = f"gdvit_{a.job}_c{start:06d}_r{int(time.time())}"
        before = time.time()
        run([
            sys.executable, str(HERE.parent / "scail2_safe" / "safe_composite.py"),
            "--generated-video", char_name, "--real-video", real_name,
            "--frames", str(CHUNK_FRAMES),
            "--width", str(a.width), "--height", str(a.height),
            "--fps", f"{real_info['fps']:.8f}",
            "--sam-model", a.sam_model,
            "--character-text", a.character_text,
            "--person-text", a.person_text,
            "--input-dir", str(a.comfy_input),
            "--prefix", f"video/{prefix}", "--server", a.server,
        ])
        for suffix, destination in cached.items():
            shutil.copy2(
                latest_output(a.comfy_output, f"{prefix}_{suffix}_*.mp4", before),
                destination,
            )
            if probe(destination)["frames"] != CHUNK_FRAMES:
                raise RuntimeError(f"MatAnyone chunk frame mismatch: {destination}")
            chunk_outputs[suffix].append(destination)

    starts_arg = ",".join(str(start) for start in starts)
    for suffix, destination in outputs.items():
        run([
            sys.executable, str(HERE / "stitch_clean_plate.py"),
            *(str(path) for path in chunk_outputs[suffix]),
            "--starts", starts_arg, "--frames", str(frames),
            "--output", str(destination),
        ])
        if probe(destination)["frames"] != frames:
            raise RuntimeError(f"stitched MatAnyone frame mismatch: {destination}")

    plan["status"] = "done"
    (a.work / "matanyone_state.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
