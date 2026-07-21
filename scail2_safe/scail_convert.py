#!/usr/bin/env python3
"""Build and run a generic SCAIL-2 character-replacement API workflow."""

from __future__ import annotations

import argparse
import json
import time
import urllib.request


def node(graph: dict, node_id: str, class_type: str, **inputs) -> str:
    graph[node_id] = {"class_type": class_type, "inputs": inputs}
    return node_id


def post_json(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url, json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    return json.loads(urllib.request.urlopen(request, timeout=30).read())


def submit_and_wait(server: str, graph: dict) -> None:
    response = post_json(server + "/prompt", {"prompt": graph})
    prompt_id = response.get("prompt_id")
    print("submitted:", prompt_id, "node_errors:", json.dumps(response.get("node_errors", {}))[:1000])
    if not prompt_id:
        raise SystemExit(1)
    started = time.time()
    while True:
        time.sleep(10)
        history = json.loads(urllib.request.urlopen(
            f"{server}/history/{prompt_id}", timeout=30
        ).read())
        if prompt_id not in history:
            print(f"  running... {time.time() - started:.0f}s", flush=True)
            continue
        status = history[prompt_id].get("status", {})
        state = status.get("status_str")
        print(f"done in {time.time() - started:.0f}s status={state}")
        if state == "error":
            for message in status.get("messages", []):
                if message[0] == "execution_error":
                    detail = message[1]
                    print("ERROR:", detail.get("node_id"), detail.get("node_type"),
                          detail.get("exception_message", "")[:800])
            raise SystemExit(1)
        return


def build_graph(args: argparse.Namespace) -> dict:
    graph: dict[str, dict] = {}

    node(graph, "video", "LoadVideo", file=args.video)
    node(graph, "video_frames", "GetVideoComponents", video=["video", 0])
    node(graph, "scaled", "ImageScale", image=["video_frames", 0],
         upscale_method="area", width=args.width, height=args.height, crop="center")
    node(graph, "reference", "LoadImage", image=args.ref)
    reference = "reference"
    if args.ref_scale < 0.999:
        if not 0.35 <= args.ref_scale <= 0.95:
            raise SystemExit("--ref-scale must be between 0.35 and 0.95")
        if args.ref_width < 1 or args.ref_height < 1:
            raise SystemExit("--ref-width and --ref-height are required with --ref-scale")
        scaled_width = max(8, round(args.ref_width * args.ref_scale))
        scaled_height = max(8, round(args.ref_height * args.ref_scale))
        node(graph, "ref_scaled", "ImageScale", image=["reference", 0],
             upscale_method="lanczos", width=scaled_width, height=scaled_height,
             crop="disabled")
        node(graph, "ref_canvas", "EmptyImage", width=args.ref_width,
             height=args.ref_height, batch_size=1, color=0xFFFFFF)
        node(graph, "ref_framed", "ImageCompositeMasked",
             destination=["ref_canvas", 0], source=["ref_scaled", 0],
             x=(args.ref_width - scaled_width) // 2,
             y=args.ref_height - scaled_height, resize_source=False)
        reference = "ref_framed"

    node(graph, "sam", "CheckpointLoaderSimple", ckpt_name=args.sam_model)
    node(graph, "driver_text", "CLIPTextEncode", clip=["sam", 1], text=args.person_text)
    node(graph, "ref_text", "CLIPTextEncode", clip=["sam", 1], text=args.ref_text)
    node(graph, "driver_track", "SAM3_VideoTrack", model=["sam", 0],
         images=["scaled", 0], conditioning=["driver_text", 0],
         detection_threshold=args.detect_threshold, max_objects=4, detect_interval=1)
    node(graph, "ref_track", "SAM3_VideoTrack", model=["sam", 0],
         images=[reference, 0], conditioning=["ref_text", 0],
         detection_threshold=args.detect_threshold, max_objects=4, detect_interval=1)
    node(graph, "colored_mask", "SCAIL2ColoredMask",
         driving_track_data=["driver_track", 0], ref_track_data=["ref_track", 0],
         object_indices=args.object_indices, sort_by="left_to_right", replacement_mode=True)

    node(graph, "unet", "UNETLoader", unet_name=args.scail_model, weight_dtype="default")
    node(graph, "dpo", "LoraLoaderModelOnly", model=["unet", 0],
         lora_name=args.dpo_lora, strength_model=1.0)
    model_tail = "dpo"
    if args.char_lora:
        node(graph, "character_lora", "LoraLoaderModelOnly", model=["dpo", 0],
             lora_name=args.char_lora, strength_model=args.char_lora_strength)
        model_tail = "character_lora"
    node(graph, "distill", "LoraLoaderModelOnly", model=[model_tail, 0],
         lora_name=args.distill_lora, strength_model=args.distill_strength)
    node(graph, "sampling", "ModelSamplingSD3", model=["distill", 0], shift=args.shift)
    node(graph, "text_encoder", "CLIPLoader", clip_name=args.text_encoder,
         type="wan", device="default")
    node(graph, "positive", "CLIPTextEncode", clip=["text_encoder", 0], text=args.prompt)
    node(graph, "negative", "CLIPTextEncode", clip=["text_encoder", 0], text=args.negative)
    node(graph, "vae", "VAELoader", vae_name=args.vae)
    node(graph, "clip_vision", "CLIPVisionLoader", clip_name=args.clip_vision)
    node(graph, "clip_encode", "CLIPVisionEncode", clip_vision=["clip_vision", 0],
         image=[reference, 0], crop="none")
    node(graph, "sampler", "KSamplerSelect", sampler_name="euler")
    node(graph, "scheduler", "BasicScheduler", model=["distill", 0],
         scheduler="simple", steps=args.steps, denoise=1.0)

    previous_output = None
    previous_scail = None
    segment_outputs: list[str] = []
    for index in range(1, args.segments + 1):
        scail = f"scail_{index}"
        inputs = {
            "positive": ["positive", 0], "negative": ["negative", 0],
            "vae": ["vae", 0], "width": args.width, "height": args.height,
            "length": args.length, "batch_size": 1, "pose_strength": 1.0,
            "pose_start": 0.0, "pose_end": 1.0,
            "video_frame_offset": 0 if previous_scail is None else [previous_scail, 3],
            "previous_frame_count": args.overlap, "pose_video": ["scaled", 0],
            "pose_video_mask": ["colored_mask", 0], "replacement_mode": True,
            "reference_image": [reference, 0],
            "reference_image_mask": ["colored_mask", 1],
            "clip_vision_output": ["clip_encode", 0],
        }
        if previous_output is not None:
            inputs["previous_frames"] = [previous_output, 0]
        node(graph, scail, "WanSCAILToVideo", **inputs)
        sample = f"sample_{index}"
        decoded = f"decoded_{index}"
        node(graph, sample, "SamplerCustom", model=["sampling", 0], add_noise=True,
             noise_seed=args.seed, cfg=1.0, positive=[scail, 0], negative=[scail, 1],
             sampler=["sampler", 0], sigmas=["scheduler", 0], latent_image=[scail, 2])
        node(graph, decoded, "VAEDecode", samples=[sample, 0], vae=["vae", 0])
        if index == 1:
            previous_output = decoded
            segment_output = decoded
        else:
            trimmed = f"trimmed_{index}"
            last = f"last_{index}"
            transferred = f"color_transfer_{index}"
            node(graph, trimmed, "ImageFromBatch", image=[decoded, 0],
                 batch_index=args.overlap, length=4096)
            node(graph, last, "ImageFromBatch", image=[previous_output, 0],
                 batch_index=-1, length=1)
            node(graph, transferred, "ColorTransfer", image_target=[trimmed, 0],
                 image_ref=[last, 0], method="reinhard_lab",
                 source_stats="per_frame", strength=1.0)
            previous_output = transferred
            segment_output = transferred
        segment_outputs.append(segment_output)
        previous_scail = scail

    concatenated = segment_outputs[0]
    for index, segment_output in enumerate(segment_outputs[1:], start=2):
        batch = f"batch_{index}"
        node(graph, batch, "ImageBatch", image1=[concatenated, 0],
             image2=[segment_output, 0])
        concatenated = batch
    node(graph, "output_video", "CreateVideo", images=[concatenated, 0], fps=args.fps)
    node(graph, "save", "SaveVideo", video=["output_video", 0],
         filename_prefix=f"{args.prefix}_full", format="auto", codec="auto")
    return graph


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", required=True, help="video filename in ComfyUI/input")
    parser.add_argument("--ref", required=True, help="reference image in ComfyUI/input")
    parser.add_argument("--prompt", required=True, help="generic character/style prompt")
    parser.add_argument("--negative", default="realistic, photorealistic, 3d render, extra people")
    parser.add_argument("--width", type=int, default=896)
    parser.add_argument("--height", type=int, default=512)
    parser.add_argument("--length", type=int, default=81)
    parser.add_argument("--segments", type=int, default=1)
    parser.add_argument("--overlap", type=int, default=5)
    parser.add_argument("--fps", type=float, default=16.0)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--steps", type=int, default=6)
    parser.add_argument("--shift", type=float, default=5.0)
    parser.add_argument("--prefix", default="video/scail2_safe/convert")
    parser.add_argument("--person-text", default="human")
    parser.add_argument("--ref-text", default="human")
    parser.add_argument("--object-indices", default="")
    parser.add_argument("--detect-threshold", type=float, default=0.5)
    parser.add_argument("--ref-scale", type=float, default=1.0)
    parser.add_argument("--ref-width", type=int, default=0)
    parser.add_argument("--ref-height", type=int, default=0)
    parser.add_argument("--char-lora", default=None, help="optional user-supplied character LoRA")
    parser.add_argument("--char-lora-strength", type=float, default=0.6)
    parser.add_argument("--scail-model", default="wan2.1_14B_SCAIL_2_fp8_scaled.safetensors")
    parser.add_argument("--dpo-lora", default="wan2.1_SCAIL_2_DPO_lora_bf16.safetensors")
    parser.add_argument("--distill-lora", default="lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors")
    parser.add_argument("--distill-strength", type=float, default=0.8)
    parser.add_argument("--sam-model", default="sam3.1_multiplex_fp16.safetensors")
    parser.add_argument("--text-encoder", default="umt5_xxl_fp8_e4m3fn_scaled.safetensors")
    parser.add_argument("--vae", default="wan_2.1_vae.safetensors")
    parser.add_argument("--clip-vision", default="clip_vision_h.safetensors")
    parser.add_argument("--server", default="http://127.0.0.1:8189")
    parser.add_argument("--dry", action="store_true", help="print API graph without submitting")
    args = parser.parse_args()
    if args.length % 4 != 1:
        raise SystemExit("--length must be 4n+1 (for example 49, 61, or 81)")
    if args.segments < 1 or args.overlap < 0 or args.overlap >= args.length:
        raise SystemExit("invalid segment or overlap settings")
    graph = build_graph(args)
    if args.dry:
        print(json.dumps(graph, indent=2, ensure_ascii=False))
        return
    submit_and_wait(args.server, graph)


if __name__ == "__main__":
    main()
