#!/usr/bin/env python3
"""LTX-2.3 Clean Plate IC-LoRA runner for ComfyUI.

The official single-stage V2V workflow remains the source of truth.  This script
converts it to API form and only replaces models, input, dimensions, prompts and
output settings, so upstream node changes stay easy to follow.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
COMFY = Path.home() / "ComfyUI"
COMFY_INPUT = COMFY / "input"
DEFAULT_WORKFLOW = (
    COMFY / "custom_nodes" / "ComfyUI-LTXVideo" / "example_workflows" / "2.3"
    / "LTX-2.3_V2V_ICLoRA_Single_Stage_Distilled.json"
)
DEFAULT_CHECKPOINT = "ltx-2.3-22b-dev-fp8.safetensors"
DEFAULT_TEXT_ENCODER = "gemma_3_12B_it_fp8_scaled.safetensors"
DEFAULT_DISTILL_LORA = "ltx-2.3-22b-distilled-lora-384-1.1.safetensors"
DEFAULT_CLEAN_LORA = "ltx-2.3-22b-ic-lora-clean-plate-1.0.safetensors"
DEFAULT_POSITIVE = (
    "An empty clean plate of the exact same location and camera movement as the source "
    "video, with every person and all person-related objects removed. Preserve the "
    "original architecture, furniture, signs, foliage, ground, lighting, reflections, "
    "perspective and handheld camera motion. Photorealistic environment, natural detail, "
    "no people, no humans, no figures and no body parts anywhere in the frame."
)
DEFAULT_NEGATIVE = (
    "person, people, human, man, woman, figure, face, head, torso, limb, arm, hand, leg, "
    "body part, clothing without a wearer, carried object, shadow of a person, reflection "
    "of a person, leftover person, ghosting, semi-transparent remnant, blurry, soft, distorted, "
    "inconsistent motion, jitter, cartoon, anime, illustration, video game, worst quality"
)


def probe(path: Path) -> dict:
    raw = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=width,height,nb_read_frames,r_frame_rate",
        "-of", "json", str(path),
    ], text=True)
    stream = json.loads(raw)["streams"][0]
    return {
        "width": int(stream["width"]),
        "height": int(stream["height"]),
        "frames": int(stream["nb_read_frames"]),
        "fps": stream["r_frame_rate"],
    }


def set_inputs(prompt: dict, class_type: str, **values) -> None:
    found = 0
    for node in prompt.values():
        if node["class_type"] == class_type:
            node["inputs"].update(values)
            found += 1
    if not found:
        raise RuntimeError(f"workflow node not found: {class_type}")


def require_model(kind: str, name: str) -> None:
    path = COMFY / "models" / kind / name
    if not path.exists():
        if name == DEFAULT_CLEAN_LORA:
            raise FileNotFoundError(
                f"{path}\nClean Plate is gated. Accept access at "
                "https://huggingface.co/Lightricks/LTX-2.3-22b-IC-LoRA-Clean-Plate"
            )
        raise FileNotFoundError(path)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=Path, required=True)
    ap.add_argument("--width", type=int, default=1024)
    ap.add_argument("--height", type=int, default=576)
    ap.add_argument("--frames", type=int, default=49)
    ap.add_argument("--fps", type=float, default=25.0)
    ap.add_argument("--seed", type=int, default=421337)
    ap.add_argument("--checkpoint", default=DEFAULT_CHECKPOINT)
    ap.add_argument("--text-encoder", default=DEFAULT_TEXT_ENCODER)
    ap.add_argument("--distill-lora", default=DEFAULT_DISTILL_LORA)
    ap.add_argument("--distill-strength", type=float, default=0.5)
    ap.add_argument("--clean-lora", default=DEFAULT_CLEAN_LORA)
    ap.add_argument("--clean-strength", type=float, default=1.0)
    ap.add_argument("--positive", default=DEFAULT_POSITIVE)
    ap.add_argument("--negative", default=DEFAULT_NEGATIVE)
    ap.add_argument("--prefix", default="video/cleanplate_ltx23")
    ap.add_argument("--workflow", type=Path, default=DEFAULT_WORKFLOW)
    ap.add_argument("--server", default="http://127.0.0.1:8188")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    if a.width % 32 or a.height % 32:
        raise SystemExit("width/height must be divisible by 32")
    if (a.frames - 1) % 8:
        raise SystemExit("frames must be 8k+1")
    info = probe(a.input)
    if info["frames"] != a.frames or info["width"] != a.width or info["height"] != a.height:
        raise SystemExit(f"input mismatch: expected {a.width}x{a.height}/{a.frames}fr, got {info}")

    require_model("checkpoints", a.checkpoint)
    require_model("text_encoders", a.text_encoder)
    require_model("loras", a.distill_lora)
    require_model("loras", a.clean_lora)
    COMFY_INPUT.mkdir(parents=True, exist_ok=True)
    input_name = "vlog2anime_cleanplate_" + a.input.name
    comfy_input = COMFY_INPUT / input_name
    if not comfy_input.exists() or comfy_input.stat().st_size != a.input.stat().st_size:
        shutil.copy2(a.input, comfy_input)

    sys.path.insert(0, str(ROOT))
    import ui2api  # noqa: PLC0415

    graph = json.loads(a.workflow.read_text())
    # Current ComfyUI exposes ResizeImageMaskNode as a dynamic V3 widget that the
    # generic UI-to-API converter cannot infer without live frontend state.
    # The clean-plate input is already exact-size, so use the stable core scaler.
    resize_nodes = [n for n in graph["nodes"] if n["type"] == "ResizeImageMaskNode"]
    if len(resize_nodes) != 1:
        raise RuntimeError(f"expected one ResizeImageMaskNode, got {len(resize_nodes)}")
    resize = resize_nodes[0]
    resize["type"] = "ImageScale"
    resize["inputs"][0]["name"] = "image"
    resize["widgets_values"] = ["lanczos", a.width, a.height, "disabled"]
    object_info = ui2api.http_json(f"{a.server}/object_info", timeout=120)
    prompt = ui2api.convert(graph, object_info)
    set_inputs(prompt, "CheckpointLoaderSimple", ckpt_name=a.checkpoint)
    set_inputs(prompt, "LTXVAudioVAELoader", ckpt_name=a.checkpoint)
    set_inputs(
        prompt, "LTXAVTextEncoderLoader", text_encoder=a.text_encoder,
        ckpt_name=a.checkpoint, device="default",
    )
    set_inputs(prompt, "LoraLoaderModelOnly", lora_name=a.distill_lora,
               strength_model=a.distill_strength)
    set_inputs(prompt, "LTXICLoRALoaderModelOnly", lora_name=a.clean_lora,
               strength_model=a.clean_strength)
    set_inputs(prompt, "LoadVideo", file=input_name)
    set_inputs(prompt, "ImageScale", upscale_method="lanczos", width=a.width,
               height=a.height, crop="disabled")
    set_inputs(prompt, "EmptyLTXVLatentVideo", width=a.width, height=a.height,
               length=a.frames, batch_size=1)
    set_inputs(prompt, "LTXVConditioning", frame_rate=a.fps)
    set_inputs(prompt, "CreateVideo", fps=a.fps)
    set_inputs(prompt, "RandomNoise", noise_seed=a.seed)
    text_nodes = [n for n in prompt.values() if n["class_type"] == "CLIPTextEncode"]
    if len(text_nodes) != 2:
        raise RuntimeError(f"expected 2 CLIPTextEncode nodes, got {len(text_nodes)}")
    for node in text_nodes:
        old = str(node["inputs"].get("text", ""))
        node["inputs"]["text"] = a.negative if "cartoon" in old else a.positive
    set_inputs(prompt, "SaveVideo", filename_prefix=a.prefix, format="auto", codec="auto")

    if a.dry:
        print(json.dumps(prompt, indent=2, ensure_ascii=False))
        return
    ui2api.run(a.server, prompt, wait=True, poll=8.0)


if __name__ == "__main__":
    main()
