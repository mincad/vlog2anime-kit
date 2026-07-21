#!/usr/bin/env python3
"""Composite SCAIL output over live action without revealing the source person."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
import urllib.request
from pathlib import Path


DEFAULT_INPUT_DIR = Path.home() / "ComfyUI" / "input"


def frame_count(name: str, input_dir: Path) -> int:
    path = Path(name).expanduser()
    if not path.is_absolute():
        path = input_dir / path
    if not path.exists():
        raise FileNotFoundError(path)
    output = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path),
    ], text=True).strip()
    return int(output.splitlines()[0])


def post_json(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url, json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    return json.loads(urllib.request.urlopen(request, timeout=30).read())


def build_graph(args: argparse.Namespace) -> dict:
    graph: dict[str, dict] = {}

    def node(node_id: str, class_type: str, **inputs) -> None:
        graph[node_id] = {"class_type": class_type, "inputs": inputs}

    node("generated", "LoadVideo", file=args.generated_video)
    node("generated_frames", "GetVideoComponents", video=["generated", 0])
    node("generated_cut", "ImageFromBatch", image=["generated_frames", 0],
         batch_index=0, length=args.frames)
    node("generated_scaled", "ImageScale", image=["generated_cut", 0],
         upscale_method="area", width=args.width, height=args.height, crop="center")
    node("real", "LoadVideo", file=args.real_video)
    node("real_frames", "GetVideoComponents", video=["real", 0])
    node("real_cut", "ImageFromBatch", image=["real_frames", 0],
         batch_index=0, length=args.frames)
    node("real_scaled", "ImageScale", image=["real_cut", 0],
         upscale_method="area", width=args.width, height=args.height, crop="center")

    node("sam", "CheckpointLoaderSimple", ckpt_name=args.sam_model)
    node("seed_frame", "ImageFromBatch", image=["generated_scaled", 0],
         batch_index=args.seed_frame, length=1)
    node("character_text", "CLIPTextEncode", clip=["sam", 1], text=args.character_text)
    node("character_detect", "SAM3_Detect", model=["sam", 0], image=["seed_frame", 0],
         conditioning=["character_text", 0], threshold=args.detect_threshold,
         refine_iterations=2, individual_masks=False)
    node("character_matte", "MatAnyone2", src_video=["generated_scaled", 0],
         mask_frame=args.seed_frame, n_warmup=10,
         foreground_MASK=["character_detect", 0], r_erode=0, r_dilate=0,
         max_internal_size=-1, max_mem_frames=5, use_long_term=False)
    node("character_mask", "ImageToMask", image=["character_matte", 0], channel="red")

    node("person_text", "CLIPTextEncode", clip=["sam", 1], text=args.person_text)
    node("person_track", "SAM3_VideoTrack", model=["sam", 0],
         images=["real_scaled", 0], conditioning=["person_text", 0],
         detection_threshold=args.detect_threshold, max_objects=args.max_objects,
         detect_interval=1)
    node("person_mask", "SAM3_TrackToMask", track_data=["person_track", 0],
         object_indices=args.person_indices)
    node("person_core", "GrowMask", mask=["person_mask", 0],
         expand=args.person_expand, tapered_corners=True)
    node("person_mid", "GrowMask", mask=["person_mask", 0],
         expand=args.person_expand + args.feather_step, tapered_corners=True)
    node("person_outer", "GrowMask", mask=["person_mask", 0],
         expand=args.person_expand + 2 * args.feather_step, tapered_corners=True)

    # The source-person core is always generated-side pixels. Two wider donor
    # bands make the boundary gradual without ever selecting real pixels inside core.
    node("donor_33", "ImageBlend", image1=["real_scaled", 0],
         image2=["generated_scaled", 0], blend_factor=0.33, blend_mode="normal")
    node("donor_67", "ImageBlend", image1=["real_scaled", 0],
         image2=["generated_scaled", 0], blend_factor=0.67, blend_mode="normal")
    node("outer_composite", "ImageCompositeMasked", destination=["real_scaled", 0],
         source=["donor_33", 0], mask=["person_outer", 0], x=0, y=0,
         resize_source=False)
    node("mid_composite", "ImageCompositeMasked", destination=["outer_composite", 0],
         source=["donor_67", 0], mask=["person_mid", 0], x=0, y=0,
         resize_source=False)
    node("safety_mask", "MaskComposite", destination=["person_core", 0],
         source=["character_mask", 0], x=0, y=0, operation="add")
    node("final", "ImageCompositeMasked", destination=["mid_composite", 0],
         source=["generated_scaled", 0], mask=["safety_mask", 0], x=0, y=0,
         resize_source=False)

    for node_id, images, suffix in (
        ("result", ["final", 0], "comp"),
        ("character_output", ["character_matte", 0], "character_matte"),
    ):
        node(f"{node_id}_video", "CreateVideo", images=images, fps=args.fps)
        node(node_id, "SaveVideo", video=[f"{node_id}_video", 0],
             filename_prefix=f"{args.prefix}_{suffix}", format="auto", codec="auto")
    for node_id, mask, suffix in (
        ("person_output", ["person_mask", 0], "person_matte"),
        ("safety_output", ["safety_mask", 0], "safety_matte"),
    ):
        node(f"{node_id}_image", "MaskToImage", mask=mask)
        node(f"{node_id}_video", "CreateVideo", images=[f"{node_id}_image", 0],
             fps=args.fps)
        node(node_id, "SaveVideo", video=[f"{node_id}_video", 0],
             filename_prefix=f"{args.prefix}_{suffix}", format="auto", codec="auto")
    return graph


def submit_and_wait(server: str, graph: dict) -> None:
    response = post_json(server + "/prompt", {"prompt": graph})
    prompt_id = response.get("prompt_id")
    print("submitted:", prompt_id, "node_errors:", json.dumps(response.get("node_errors", {}))[:1000])
    if not prompt_id:
        raise SystemExit(1)
    started = time.time()
    while True:
        time.sleep(8)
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--generated-video", required=True,
                        help="SCAIL full video filename in ComfyUI/input")
    parser.add_argument("--real-video", required=True,
                        help="source video filename in ComfyUI/input")
    parser.add_argument("--frames", type=int, default=0,
                        help="0 uses the shorter input")
    parser.add_argument("--width", type=int, default=896)
    parser.add_argument("--height", type=int, default=512)
    parser.add_argument("--fps", type=float, default=16.0)
    parser.add_argument("--seed-frame", type=int, default=10)
    parser.add_argument("--character-text", default="girl")
    parser.add_argument("--person-text", default="human")
    parser.add_argument("--person-indices", default="",
                        help="empty selects all detected source people")
    parser.add_argument("--max-objects", type=int, default=4)
    parser.add_argument("--detect-threshold", type=float, default=0.5)
    parser.add_argument("--person-expand", type=int, default=16)
    parser.add_argument("--feather-step", type=int, default=8)
    parser.add_argument("--sam-model", default="sam3.1_multiplex_fp16.safetensors")
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT_DIR)
    parser.add_argument("--prefix", default="video/scail2_safe/composite")
    parser.add_argument("--server", default="http://127.0.0.1:8189")
    parser.add_argument("--dry", action="store_true")
    args = parser.parse_args()
    if args.frames <= 0:
        args.frames = min(
            frame_count(args.generated_video, args.input_dir),
            frame_count(args.real_video, args.input_dir),
        )
    if args.frames < 1:
        raise SystemExit("no video frames")
    args.seed_frame = min(max(args.seed_frame, 0), args.frames - 1)
    graph = build_graph(args)
    if args.dry:
        print(json.dumps(graph, indent=2, ensure_ascii=False))
        return
    submit_and_wait(args.server, graph)


if __name__ == "__main__":
    main()
