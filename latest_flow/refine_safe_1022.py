#!/usr/bin/env python3
"""Mask-locked Wan2.2 low-noise refinement with the 1022 LightX2V LoRA.

The SCAIL safety matte is used both as latent noise mask and final composite
mask. The real background stays pixel-stable and the original-person region
can never be selected from the real video after refinement.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
import urllib.request
from pathlib import Path


INPUT_DIR = Path.home() / "ComfyUI" / "input"
OUTPUT_DIR = Path.home() / "ComfyUI" / "output"
DEFAULT_PROMPT = (
    "anime character, hand-drawn pencil and ink illustration, irregular sketchy linework, "
    "flat colors, preserve the generated character identity, clothing, pose, body scale, "
    "camera framing and scene lighting, clean face and hands, consistent linework"
)
DEFAULT_NEGATIVE = (
    "realistic person, photorealistic skin, 3d render, identity drift, clothing change, "
    "extra person, duplicate character, extra limbs, extra fingers, oversized head, "
    "giant character, close-up, cropped body, background change"
)


def resolve_input(name: str) -> Path:
    path = Path(name).expanduser()
    if not path.is_absolute():
        path = INPUT_DIR / path
    if not path.exists():
        raise FileNotFoundError(path)
    return path


def frame_count(path: Path) -> int:
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path),
    ], text=True).strip()
    return int(out.splitlines()[0])


def make_chunk(src: Path, dst: Path, start: int, actual: int, target: int, mask: bool) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    vf = (
        f"trim=start_frame={start}:end_frame={start + actual},setpts=PTS-STARTPTS,"
        f"tpad=stop_mode=clone:stop_duration={(target - actual) / 16:.6f}"
    )
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vf", vf,
        "-frames:v", str(target), "-an", "-c:v", "libx264",
        "-crf", "0" if mask else "12", "-pix_fmt", "yuv420p", str(dst),
    ], check=True)


def build_graph(a: argparse.Namespace, video: str, mask: str, length: int, prefix: str) -> dict:
    g: dict[str, dict] = {}

    def node(nid: str, ctype: str, **inputs) -> None:
        g[nid] = {"class_type": ctype, "inputs": inputs}

    node("vin", "LoadVideo", file=video)
    node("vfr", "GetVideoComponents", video=["vin", 0])
    node("vcut", "ImageFromBatch", image=["vfr", 0], batch_index=0, length=length)
    node("vscale", "ImageScale", image=["vcut", 0], upscale_method="area",
         width=a.width, height=a.height, crop="center")
    node("min", "LoadVideo", file=mask)
    node("mfr", "GetVideoComponents", video=["min", 0])
    node("mcut", "ImageFromBatch", image=["mfr", 0], batch_index=0, length=length)
    node("mscale", "ImageScale", image=["mcut", 0], upscale_method="area",
         width=a.width, height=a.height, crop="center")
    node("mraw", "ImageToMask", image=["mscale", 0], channel="red")
    node("mhard", "ThresholdMask", mask=["mraw", 0], value=0.5)
    node("mblend", "GrowMaskWithBlur", mask=["mhard", 0], expand=a.mask_expand,
         incremental_expandrate=0.0, tapered_corners=True, flip_input=False,
         blur_radius=a.mask_feather, lerp_alpha=1.0, decay_factor=1.0,
         fill_holes=True)

    node("unet", "UNETLoader",
         unet_name="wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors",
         weight_dtype="default")
    node("sampling", "ModelSamplingSD3", model=["unet", 0], shift=8.0)
    node("distill", "LoraLoaderModelOnly", model=["sampling", 0],
         lora_name="wan2.2_i2v_A14b_low_noise_lora_rank64_lightx2v_4step_1022.safetensors",
         strength_model=1.0)
    model_tail = "distill"
    if a.char_lora:
        node("char", "LoraLoaderModelOnly", model=[model_tail, 0],
             lora_name=a.char_lora, strength_model=a.char_lora_strength)
        model_tail = "char"

    node("clip", "CLIPLoader", clip_name="umt5_xxl_fp8_e4m3fn_scaled.safetensors",
         type="wan", device="default")
    node("pos", "CLIPTextEncode", clip=["clip", 0], text=a.prompt)
    node("neg", "CLIPTextEncode", clip=["clip", 0], text=a.negative)
    # 1022 low-noise I2V is the Wan 2.1 latent layout. wan2.2_vae produces
    # 48-channel latents here and fails against the model's 16-channel input.
    node("vae", "VAELoader", vae_name="wan_2.1_vae.safetensors")
    node("first", "ImageFromBatch", image=["vscale", 0], batch_index=0, length=1)
    node("i2v", "WanImageToVideo", positive=["pos", 0], negative=["neg", 0],
         vae=["vae", 0], width=a.width, height=a.height, length=length, batch_size=1,
         start_image=["first", 0])
    node("encode", "VAEEncode", pixels=["vscale", 0], vae=["vae", 0])
    node("masked", "SetLatentNoiseMask", samples=["encode", 0], mask=["mblend", 0])
    node("sample", "KSampler", model=[model_tail, 0], seed=a.seed, steps=4, cfg=1.0,
         sampler_name="euler", scheduler="simple", positive=["i2v", 0],
         negative=["i2v", 1], latent_image=["masked", 0], denoise=a.denoise)
    node("decode", "VAEDecode", samples=["sample", 0], vae=["vae", 0])
    node("final", "ImageCompositeMasked", destination=["vscale", 0], source=["decode", 0],
         x=0, y=0, resize_source=False, mask=["mblend", 0])
    node("video", "CreateVideo", images=["final", 0], fps=16)
    node("save", "SaveVideo", video=["video", 0], filename_prefix=prefix,
         format="mp4", codec="h264")
    return g


def post(url: str, payload: dict) -> dict:
    req = urllib.request.Request(url, json.dumps(payload).encode(),
                                 {"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def run_graph(server: str, graph: dict, prefix: str) -> Path:
    started = time.time()
    response = post(server + "/prompt", {"prompt": graph})
    pid = response.get("prompt_id")
    print("submitted:", pid, "node_errors:", json.dumps(response.get("node_errors", {}))[:1000])
    if not pid:
        raise RuntimeError("prompt rejected")
    while True:
        time.sleep(8)
        history = json.loads(urllib.request.urlopen(
            f"{server}/history/{pid}", timeout=30).read())
        if pid not in history:
            print(f"  running... {time.time() - started:.0f}s", flush=True)
            continue
        status = history[pid].get("status", {})
        if status.get("status_str") != "success":
            raise RuntimeError(json.dumps(status.get("messages", []), ensure_ascii=False)[:3000])
        break
    base = OUTPUT_DIR / Path(prefix).parent
    matches = [
        p for p in base.glob(Path(prefix).name + "*.mp4")
        if p.stat().st_mtime >= started - 2
    ]
    if not matches:
        raise RuntimeError(f"refine output not found under {base}")
    return max(matches, key=lambda p: p.stat().st_mtime)


def merge_chunks(chunks: list[tuple[Path, int, int]], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for path, _, _ in chunks:
        cmd += ["-i", str(path)]
    filters, labels = [], []
    for i, (_, actual, skip) in enumerate(chunks):
        filters.append(
            f"[{i}:v]trim=start_frame={skip}:end_frame={actual},setpts=PTS-STARTPTS[v{i}]"
        )
        labels.append(f"[v{i}]")
    filters.append("".join(labels) + f"concat=n={len(chunks)}:v=1:a=0[out]")
    cmd += ["-filter_complex", ";".join(filters), "-map", "[out]", "-an",
            "-c:v", "libx264", "-crf", "12", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(output)]
    subprocess.run(cmd, check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True, help="safe hybrid video in ComfyUI/input")
    ap.add_argument("--mask", required=True, help="current safety matte in ComfyUI/input")
    ap.add_argument("--output", required=True, help="final local mp4 path")
    ap.add_argument("--frames", type=int, default=0)
    ap.add_argument("--width", type=int, default=1216)
    ap.add_argument("--height", type=int, default=704)
    ap.add_argument("--chunk", type=int, default=77)
    ap.add_argument("--overlap", type=int, default=5)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--denoise", type=float, default=0.30)
    ap.add_argument("--mask-expand", type=int, default=4)
    ap.add_argument("--mask-feather", type=float, default=6.0)
    ap.add_argument("--char-lora", default="",
                    help="optional character LoRA filename in ComfyUI/models/loras")
    ap.add_argument("--char-lora-strength", type=float, default=0.6)
    ap.add_argument("--prompt", default=DEFAULT_PROMPT)
    ap.add_argument("--negative", default=DEFAULT_NEGATIVE)
    ap.add_argument("--tag", default="refine1022")
    ap.add_argument("--server", default="http://127.0.0.1:8188")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    if a.chunk % 4 != 1 or a.overlap < 0 or a.overlap >= a.chunk:
        raise SystemExit("chunk must be 4n+1 and overlap must be smaller than chunk")
    a.tag = re.sub(r"[^A-Za-z0-9._-]+", "_", a.tag)
    video_path, mask_path = resolve_input(a.video), resolve_input(a.mask)
    total = min(frame_count(video_path), frame_count(mask_path))
    if a.frames > 0:
        total = min(total, a.frames)
    if total < 1:
        raise SystemExit("no frames")
    if a.dry:
        actual = min(total, a.chunk)
        length = min(a.chunk, ((actual - 1 + 3) // 4) * 4 + 1)
        print(json.dumps(build_graph(a, Path(a.video).name, Path(a.mask).name, length,
                                     f"video/refine1022/{a.tag}_c000"),
                         ensure_ascii=False, indent=2))
        return

    step = a.chunk - a.overlap
    refined: list[tuple[Path, int, int]] = []
    start = 0
    index = 0
    while start < total:
        actual = min(a.chunk, total - start)
        target = min(a.chunk, ((actual - 1 + 3) // 4) * 4 + 1)
        vname = f"refine1022/{a.tag}/video_c{index:03d}.mp4"
        mname = f"refine1022/{a.tag}/mask_c{index:03d}.mp4"
        make_chunk(video_path, INPUT_DIR / vname, start, actual, target, mask=False)
        make_chunk(mask_path, INPUT_DIR / mname, start, actual, target, mask=True)
        prefix = f"video/refine1022/{a.tag}_c{index:03d}"
        graph = build_graph(a, vname, mname, target, prefix)
        out = run_graph(a.server, graph, prefix)
        refined.append((out, actual, 0 if index == 0 else min(a.overlap, actual)))
        print(f"chunk {index}: start={start} actual={actual} target={target} -> {out}")
        if start + actual >= total:
            break
        start += step
        index += 1
    merge_chunks(refined, Path(a.output).expanduser())
    print(f"done: {a.output} frames={total}")


if __name__ == "__main__":
    main()
