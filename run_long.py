#!/usr/bin/env python3
"""run_long.py — Wan 2.2 Animate 長尺チャンク連結 V2V (vlog→アニメ)

editable ワークフローをベースに、ネイティブ WanAnimateToVideo の
continue_motion + video_frame_offset でチャンクを連結して任意長を生成する。

- 前処理(ViTPose/顔crop)は全尺1回 → 以降チャンクは ComfyUI ノードキャッシュで再利用
- チャンクごとに PNG 連番を保存、state.json でレジューム可能 (DGXハードハング対策)
- 仕上げ: 重複5フレームを捨てて結合 → raw.mp4 (16fps) + rembg isnet-anime RGBA連番
  + ProRes4444 (AE投入用)

使い方例:
  python3 run_long.py --video ~/ComfyUI/input/vlog_full16.mp4 --run myvlog
  python3 run_long.py --video <path> --run myvlog --resume     # 続きから
  python3 run_long.py ... --landscape                          # 1024x576
  python3 run_long.py ... --max-frames 160                     # 検証用に頭だけ

要件: ComfyUI が :8188 で稼働、rembg は ~/comfyui-env に導入済み。
"""
import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ui2api  # noqa: E402

COMFY = Path.home() / "ComfyUI"
WORKFLOW = COMFY / "user/default/workflows/vlog2anime_editable.json"
VENV_PY = str(Path.home() / "comfyui-env/bin/python")
CM = 5  # continue_motion_max_frames (5 → trim_image も 5 で一致)


def res_wh(args):
    """出力解像度 (--landscape/--hd)"""
    if args.landscape:
        return (1280, 720) if args.hd else (1024, 576)
    return (720, 1280) if args.hd else (480, 832)


def ffprobe_frames(video, fps):
    dur = float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(video)]).strip())
    return int(dur * fps)


def build_base_prompt(args, object_info):
    graph = json.load(open(WORKFLOW))
    p = ui2api.convert(graph, object_info)
    # --- 入力動画 ---
    p["13"]["inputs"].update({
        "video": args.video_name,
        "force_rate": float(args.fps),
        "frame_load_cap": 0,          # 全尺ロード (キャッシュされ1回きり)
        "custom_width": (1600 if args.hd else 1280) if args.landscape else 0,
        "custom_height": 0 if args.landscape else (1440 if args.hd else 1080),
    })
    # --- 解像度 (--hd = Wan Animateの学習中心720p級。identity/服/髪の転写が向上) ---
    if args.landscape:
        w, h = (1280, 720) if args.hd else (1024, 576)
    else:
        w, h = (720, 1280) if args.hd else (480, 832)
    p["14"]["inputs"].update({"width": w, "height": h,
                              "crop": "disabled" if args.landscape else "center"})
    p["16"]["inputs"].update({"width": w, "height": h})
    p["17"]["inputs"].update({"width": w, "height": h})
    p["18"]["inputs"].update({"width": w, "height": h})
    # --- 参照画像・シード・プロンプト ---
    p["11"]["inputs"]["image"] = args.ref
    # 参照は動画アスペクトへパディングして渡す (WanAnimateToVideo内部の歪みスケール回避。
    # アイデンティティはVAE参照latent由来なので歪みは忠実度に直結する)
    p["110"] = {"class_type": "ImageResizeKJv2",
                "inputs": {"image": ["11", 0], "width": w, "height": h,
                           "upscale_method": "lanczos", "keep_proportion": "pad_edge_pixel",
                           "pad_color": "255, 255, 255", "crop_position": "center",
                           "divisible_by": 2, "device": "cpu"}}
    p["18"]["inputs"]["reference_image"] = ["110", 0]
    if args.retarget:
        # 骨格をアニメキャラの体型比率にリターゲット (頭身差によるシルエット破綻対策)
        p["16"]["inputs"]["retarget_image"] = ["110", 0]
    if args.no_draw_head:
        # 実写の頭キーポイントを描かない → 頭部シルエットは参照latentに委ねる
        p["17"]["inputs"]["draw_head"] = False
    p["19"]["inputs"]["seed"] = args.seed
    p["19"]["inputs"]["steps"] = args.steps
    p["19"]["inputs"]["cfg"] = args.cfg
    p["5"]["inputs"]["strength_model"] = args.lightx2v
    if args.no_distill:
        # lightx2v蒸留LoRAをバイパス (要 steps>=20, cfg 3-5)
        p["19"]["inputs"]["model"] = p["5"]["inputs"]["model"]
    if args.prompt:
        p["7"]["inputs"]["text"] = args.prompt
    # --- trim_latent バグ修正: 参照画像latentを出力から除去 ---
    p["20"]["inputs"]["trim_amount"] = ["18", 3]
    # --- 出力枝を差し替え: チャンクはPNG連番のみ (rembg等は結合後にCLIで) ---
    for nid in ("24", "25", "26", "27", "28", "29", "30"):
        p.pop(nid, None)
    p["100"] = {"class_type": "SaveImage",
                "inputs": {"images": ["21", 0], "filename_prefix": "PLACEHOLDER"}}
    if args.char_lora:
        # KSampler直前に挿す (relight/lightx2vの後)
        p["101"] = {"class_type": "LoraLoaderModelOnly",
                    "inputs": {"model": p["19"]["inputs"]["model"],
                               "lora_name": args.char_lora,
                               "strength_model": args.char_lora_strength}}
        p["19"]["inputs"]["model"] = ["101", 0]
    if args.enhance:
        add_enhancer(p, args)
    if args.composite:
        add_compositor(p, args)
    return p


def ensure_lownoise_model(p, args):
    """i2v low-noise 14B + 4step LoRA (enhancer/compositor 共用)。
    --refine-relight / --refine-char-lora でリファインを「ミニreplace」化
    (照明なじませ＋絵柄固定。denoiseを0.4前後へ上げる余地を作る)"""
    if "202" in p:
        return "209" if "209" in p else "208" if "208" in p else "202"
    p["200"] = {"class_type": "UNETLoader",
                "inputs": {"unet_name": "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors",
                           "weight_dtype": "default"}}
    p["201"] = {"class_type": "ModelSamplingSD3",
                "inputs": {"model": ["200", 0], "shift": 8.0}}
    p["202"] = {"class_type": "LoraLoaderModelOnly",
                "inputs": {"model": ["201", 0],
                           "lora_name": "wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors",
                           "strength_model": 1.0}}
    tail = "202"
    if args.refine_relight > 0:
        p["208"] = {"class_type": "LoraLoaderModelOnly",
                    "inputs": {"model": [tail, 0],
                               "lora_name": "WanAnimate_relight_lora_fp16.safetensors",
                               "strength_model": args.refine_relight}}
        tail = "208"
    if args.refine_char_lora:
        p["209"] = {"class_type": "LoraLoaderModelOnly",
                    "inputs": {"model": [tail, 0],
                               "lora_name": args.refine_char_lora,
                               "strength_model": args.refine_char_lora_strength}}
        tail = "209"
    return tail


def add_enhancer(p, args):
    """二段目: i2v low-noise で低denoise再描画 (手指・顔のディテール補強)。
    一段目の生フレーム(node 21)はそのまま node 100 に保存し(=次チャンクのtail用)、
    強調版を node 210 に別途保存する。"""
    w, h = res_wh(args)
    refine_model = ensure_lownoise_model(p, args)
    p["203"] = {"class_type": "ImageFromBatch",   # 一段目の先頭フレーム
                "inputs": {"image": ["21", 0], "batch_index": 0, "length": 1}}
    p["204"] = {"class_type": "WanImageToVideo",  # concat条件 (latentは使わない)
                "inputs": {"positive": ["7", 0], "negative": ["8", 0], "vae": ["9", 0],
                           "width": w, "height": h, "length": args.chunk, "batch_size": 1,
                           "start_image": ["203", 0]}}
    p["205"] = {"class_type": "VAEEncode",
                "inputs": {"pixels": ["21", 0], "vae": ["9", 0]}}
    p["206"] = {"class_type": "KSampler",
                "inputs": {"model": [refine_model, 0],
                           "positive": ["204", 0], "negative": ["204", 1],
                           "latent_image": ["205", 0],
                           "seed": args.seed, "steps": 4, "cfg": 1.0,
                           "sampler_name": "euler", "scheduler": "simple",
                           "denoise": args.enhance_denoise}}
    p["207"] = {"class_type": "VAEDecode",
                "inputs": {"samples": ["206", 0], "vae": ["9", 0]}}
    p["210"] = {"class_type": "SaveImage",
                "inputs": {"images": ["207", 0], "filename_prefix": "PLACEHOLDER_ENH"}}


def add_compositor(p, args):
    """ハイブリッド合成: moveモードのアニメ(node 21, グレー背景)を実写(node 14)へ
    ワークフロー内合成し、低denoiseリファインで照明なじませ＆エッジ/ちらつきを
    ビデオモデルに吸収させる。tail連結は常に生フレーム(node 100)側なので不干渉。
    - 302 batch_index はチャンク毎に chunk_prompt() が設定 (実写フレーム窓の切り出し)
    - 316 = リファイン前の粗合成 (A/B確認用)"""
    w, h = res_wh(args)
    refine_model = ensure_lownoise_model(p, args)
    if args.matte == "v2":
        # 差分マッティング+デスピル。輪郭線の消失/ガタつきが未解決のためオプトイン
        p["300"] = {"class_type": "CharMatteV2",
                    "inputs": {"images": ["21", 0], "key_lo": 8.0, "key_hi": 22.0,
                               "model": "isnet-anime", "temporal_radius": 1,
                               "band_erode": 8, "band_dilate": 12}}
        matte_mask, comp_src_img = ["300", 1], ["300", 0]
    else:
        # 既定 v1: 実績のある境界品質 (qfix9d/pencil_long1)
        p["300"] = {"class_type": "StableCharMatte",
                    "inputs": {"images": ["21", 0], "key_lo": 8.0, "key_hi": 22.0,
                               "use_rembg": True, "model": "isnet-anime",
                               "temporal_radius": 1,
                               "fill_holes": not args.no_fill_holes}}
        matte_mask, comp_src_img = ["300", 0], ["21", 0]
    p["301"] = {"class_type": "GrowMaskWithBlur",   # 軽いフェザーのみ (拡張すると灰が漏れる)
                "inputs": {"mask": matte_mask, "expand": args.comp_expand,
                           "incremental_expandrate": 0.0, "tapered_corners": True,
                           "flip_input": False, "blur_radius": args.comp_feather,
                           "lerp_alpha": 1.0, "decay_factor": 1.0, "fill_holes": True}}
    p["302"] = {"class_type": "ImageFromBatch",     # 実写フレームをチャンク窓で切り出し
                "inputs": {"image": ["14", 0], "batch_index": 0, "length": args.chunk}}
    comp_bg = ["302", 0]
    if not args.no_leftover_inpaint:
        # クリーンプレート: 実写の人物領域全体を先にインペイント(無人の部屋)してから
        # アニメを載せる。残余(はみ出し)の細切れマスクを個別に消すより時間的に安定
        # (細マスクはlatentの空間1/8・時間1/4圧縮で潰れ、周辺フレームから元絵が復元される)
        p["320"] = {"class_type": "AnimeRembgMatte",     # 実写人物マスク
                    "inputs": {"images": ["302", 0], "model": args.leftover_model,
                               "post_process": True}}
        p["328"] = {"class_type": "GrowMaskWithBlur",
                    "inputs": {"mask": ["320", 1], "expand": 16,
                               "incremental_expandrate": 0.0, "tapered_corners": True,
                               "flip_input": False, "blur_radius": 8.0,
                               "lerp_alpha": 1.0, "decay_factor": 1.0, "fill_holes": True}}
        p["329"] = {"class_type": "CLIPTextEncode",      # インペイントは背景専用プロンプト
                    "inputs": {"clip": ["6", 0],
                               "text": "empty room interior, plain walls, static background, "
                                       "no people, no objects, nothing in the foreground"}}
        p["330"] = {"class_type": "WanImageToVideo",
                    "inputs": {"positive": ["329", 0], "negative": ["8", 0], "vae": ["9", 0],
                               "width": w, "height": h, "length": args.chunk,
                               "batch_size": 1}}
        p["332"] = {"class_type": "VAEEncode",
                    "inputs": {"pixels": ["302", 0], "vae": ["9", 0]}}
        p["324"] = {"class_type": "SetLatentNoiseMask",
                    "inputs": {"samples": ["332", 0], "mask": ["328", 0]}}
        p["325"] = {"class_type": "KSampler",
                    "inputs": {"model": [refine_model, 0],
                               "positive": ["330", 0], "negative": ["330", 1],
                               "latent_image": ["324", 0],
                               "seed": args.seed, "steps": 4, "cfg": 1.0,
                               "sampler_name": "euler", "scheduler": "simple",
                               "denoise": 1.0}}
        p["326"] = {"class_type": "VAEDecode",           # = クリーンプレート
                    "inputs": {"samples": ["325", 0], "vae": ["9", 0]}}
        comp_bg = ["326", 0]
    p["303"] = {"class_type": "ImageCompositeMasked",
                "inputs": {"destination": comp_bg, "source": comp_src_img,
                           "x": 0, "y": 0, "resize_source": False, "mask": ["301", 0]}}
    comp_src = "303"
    if args.env_light > 0 or args.env_cast > 0:
        # 環境光プリグレード (決定論的・チラつきゼロ)。リファイン前に入れて
        # relight+denoiseで「一貫した陰影」として焼き込ませる
        w8, h8 = max(8, w // 8), max(8, h // 8)
        if args.env_cast > 0:
            # a) 背景の色調転写 (mvgd=グローバルアフィン、フレーム1:1でチラつき低)
            p["380"] = {"class_type": "ColorMatch",
                        "inputs": {"image_ref": ["302", 0], "image_target": ["303", 0],
                                   "method": "mvgd", "strength": args.env_cast,
                                   "multithread": True}}
            p["381"] = {"class_type": "ImageCompositeMasked",  # キャラ領域のみ適用
                        "inputs": {"destination": ["303", 0], "source": ["380", 0],
                                   "x": 0, "y": 0, "resize_source": False,
                                   "mask": ["301", 0]}}
            comp_src = "381"
        if args.env_light > 0:
            # b) ライトラップ: 背景の大ボケ×エッジ内帯をscreen (窓明かりの回り込み)
            p["382"] = {"class_type": "ImageScale",   # 1/8縮小→戻しで大半径ボケ
                        "inputs": {"image": ["302", 0], "upscale_method": "bilinear",
                                   "width": w8, "height": h8, "crop": "disabled"}}
            p["383"] = {"class_type": "ImageScale",
                        "inputs": {"image": ["382", 0], "upscale_method": "bilinear",
                                   "width": w, "height": h, "crop": "disabled"}}
            p["384"] = {"class_type": "GrowMaskWithBlur",   # 内側にエロード
                        "inputs": {"mask": matte_mask, "expand": -6,
                                   "incremental_expandrate": 0.0, "tapered_corners": True,
                                   "flip_input": False, "blur_radius": 0.0,
                                   "lerp_alpha": 1.0, "decay_factor": 1.0,
                                   "fill_holes": False}}
            p["385"] = {"class_type": "MaskComposite",      # エッジ内帯 = α − erode(α)
                        "inputs": {"destination": ["301", 0], "source": ["384", 0],
                                   "x": 0, "y": 0, "operation": "subtract"}}
            p["386"] = {"class_type": "ImageBlend",
                        "inputs": {"image1": [comp_src, 0], "image2": ["383", 0],
                                   "blend_mode": "screen",
                                   "blend_factor": args.env_light}}
            p["387"] = {"class_type": "ImageCompositeMasked",
                        "inputs": {"destination": [comp_src, 0], "source": ["386", 0],
                                   "x": 0, "y": 0, "resize_source": False,
                                   "mask": ["385", 0]}}
            comp_src = "387"
    p["310"] = {"class_type": "ImageFromBatch",
                "inputs": {"image": [comp_src, 0], "batch_index": 0, "length": 1}}
    p["311"] = {"class_type": "WanImageToVideo",
                "inputs": {"positive": ["7", 0], "negative": ["8", 0], "vae": ["9", 0],
                           "width": w, "height": h, "length": args.chunk, "batch_size": 1,
                           "start_image": ["310", 0]}}
    p["312"] = {"class_type": "VAEEncode",
                "inputs": {"pixels": [comp_src, 0], "vae": ["9", 0]}}
    p["313"] = {"class_type": "KSampler",
                "inputs": {"model": [refine_model, 0],
                           "positive": ["311", 0], "negative": ["311", 1],
                           "latent_image": ["312", 0],
                           "seed": args.seed, "steps": 4, "cfg": 1.0,
                           "sampler_name": "euler", "scheduler": "simple",
                           "denoise": args.composite_denoise}}
    p["314"] = {"class_type": "VAEDecode",
                "inputs": {"samples": ["313", 0], "vae": ["9", 0]}}
    p["315"] = {"class_type": "SaveImage",
                "inputs": {"images": ["314", 0], "filename_prefix": "PLACEHOLDER_CMP"}}
    p["316"] = {"class_type": "SaveImage",
                "inputs": {"images": [comp_src, 0], "filename_prefix": "PLACEHOLDER_CRUDE"}}
    if args.split_output:
        # AE用分離出力: 再生成領域M = キャラマット ∪ 実写人物領域(クリーンプレート範囲)
        # fg = リファイン済みフレーム×M (RGBA) / bg = 実写×(1-M) / matte = M
        if "328" in p:  # クリーンプレート有効時は人物領域も再生成に含まれる
            p["340"] = {"class_type": "MaskComposite",
                        "inputs": {"destination": ["301", 0], "source": ["328", 0],
                                   "x": 0, "y": 0, "operation": "add"}}
            m_src = "340"
        else:
            m_src = "301"
        p["341"] = {"class_type": "GrowMaskWithBlur",   # 境界ブレンド帯
                    "inputs": {"mask": [m_src, 0], "expand": 4,
                               "incremental_expandrate": 0.0, "tapered_corners": True,
                               "flip_input": False, "blur_radius": 6.0,
                               "lerp_alpha": 1.0, "decay_factor": 1.0, "fill_holes": False}}
        p["342"] = {"class_type": "InvertMask", "inputs": {"mask": ["341", 0]}}
        p["343"] = {"class_type": "JoinImageWithAlpha",  # JoinのMASKは1=透明
                    "inputs": {"image": ["314", 0], "alpha": ["342", 0]}}
        p["344"] = {"class_type": "SaveImage",
                    "inputs": {"images": ["343", 0], "filename_prefix": "PLACEHOLDER_FG"}}
        # bgの穴はfgより一回り小さいハードエッジに (両側フェザーだと重ねた時に
        # 合成アルファ<1の透け帯ができる。fgの完全不透明域(>0.9)だけを穴にし、
        # 半透明領域(髪の透け等)はbgを残してfgのアルファ合成に任せる)
        p["351"] = {"class_type": "ThresholdMask",
                    "inputs": {"mask": [m_src, 0], "value": 0.9}}
        p["349"] = {"class_type": "GrowMaskWithBlur",
                    "inputs": {"mask": ["351", 0], "expand": -8,
                               "incremental_expandrate": 0.0, "tapered_corners": True,
                               "flip_input": False, "blur_radius": 0.0,
                               "lerp_alpha": 1.0, "decay_factor": 1.0, "fill_holes": False}}
        p["345"] = {"class_type": "JoinImageWithAlpha",
                    "inputs": {"image": ["302", 0], "alpha": ["349", 0]}}
        p["346"] = {"class_type": "SaveImage",
                    "inputs": {"images": ["345", 0], "filename_prefix": "PLACEHOLDER_BG"}}
        p["347"] = {"class_type": "MaskToImage", "inputs": {"mask": ["341", 0]}}
        p["348"] = {"class_type": "SaveImage",
                    "inputs": {"images": ["347", 0], "filename_prefix": "PLACEHOLDER_MATTE"}}


def chunk_prompt(base, args, idx, offset, tail_dir, comp_len=None):
    p = copy.deepcopy(base)
    p["18"]["inputs"]["length"] = args.chunk
    p["18"]["inputs"]["video_frame_offset"] = offset
    p["18"]["inputs"]["continue_motion_max_frames"] = CM
    # ノンス入りプレフィックス: レジューム時に同一プロンプトだと SaveImage まで
    # キャッシュされ何も保存されない → 保存ノードだけキャッシュを貫通させる
    nonce = int(time.time())
    p["100"]["inputs"]["filename_prefix"] = f"{args.run}/chunk_{idx:03d}/f{nonce}"
    if "210" in p:
        p["204"]["inputs"]["length"] = args.chunk
        p["210"]["inputs"]["filename_prefix"] = f"{args.run}/chunk_{idx:03d}_enh/f{nonce}"
    if "315" in p:
        # 生成が実際にカバーする実写フレーム窓 = offset_eff .. offset_eff+chunk
        # (i>0 はノード内部で offset -= CM されるのに合わせる)
        p["302"]["inputs"]["batch_index"] = offset - (CM if idx > 0 else 0)
        p["311"]["inputs"]["length"] = args.chunk
        p["315"]["inputs"]["filename_prefix"] = f"{args.run}/chunk_{idx:03d}_cmp/f{nonce}"
        p["316"]["inputs"]["filename_prefix"] = f"{args.run}/chunk_{idx:03d}_crude/f{nonce}"
        if "344" in p:
            p["344"]["inputs"]["filename_prefix"] = f"{args.run}/chunk_{idx:03d}_fg/f{nonce}"
            p["346"]["inputs"]["filename_prefix"] = f"{args.run}/chunk_{idx:03d}_bg/f{nonce}"
            p["348"]["inputs"]["filename_prefix"] = f"{args.run}/chunk_{idx:03d}_matte/f{nonce}"
        if comp_len:
            # 最終チャンク: 実写側が生成長より短い → 合成系だけ実写の残数にトリム
            # (1段目は77生成のままにして tail 連結・継続性を保つ)
            p["360"] = {"class_type": "ImageFromBatch",
                        "inputs": {"image": ["21", 0], "batch_index": 0,
                                   "length": comp_len}}
            p["300"]["inputs"]["images"] = ["360", 0]
            if p["303"]["inputs"]["source"] == ["21", 0]:
                p["303"]["inputs"]["source"] = ["360", 0]
            p["302"]["inputs"]["length"] = comp_len
            p["311"]["inputs"]["length"] = comp_len
            if "330" in p:
                p["330"]["inputs"]["length"] = comp_len
    if idx > 0:
        p["102"] = {"class_type": "VHS_LoadImagesPath",
                    "inputs": {"directory": str(tail_dir)}}
        p["18"]["inputs"]["continue_motion"] = ["102", 0]
    return p


def chunk_frames(out_root, idx, suffix=""):
    d = out_root / f"chunk_{idx:03d}{suffix}"
    return sorted(d.glob("*.png")) if d.is_dir() else []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True, help="入力動画 (ComfyUI/input 外なら自動コピー)")
    ap.add_argument("--ref", default="anime_ref_char.png", help="参照キャラ画像 (input内)")
    ap.add_argument("--prompt", default="", help="ポジティブプロンプト差し替え (省略=ワークフロー既定)")
    ap.add_argument("--run", required=True, help="実行タグ (出力サブフォルダ名)")
    ap.add_argument("--chunk", type=int, default=77, help="チャンク長 (4n+1)")
    ap.add_argument("--fps", type=int, default=16)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--landscape", action="store_true", help="1024x576 (既定: 480x832)")
    ap.add_argument("--hd", action="store_true",
                    help="720p級 (横1280x720/縦720x1280)。品質↑・時間/メモリ≈2.3倍")
    ap.add_argument("--max-frames", type=int, default=0, help="先頭Nフレームだけ処理 (検証用)")
    ap.add_argument("--char-lora", default=None, help="WanキャラLoRAファイル名 (loras/内)")
    ap.add_argument("--char-lora-strength", type=float, default=1.0)
    ap.add_argument("--steps", type=int, default=6, help="一段目のステップ数")
    ap.add_argument("--cfg", type=float, default=1.0, help="一段目のCFG (蒸留あり=1.0固定)")
    ap.add_argument("--lightx2v", type=float, default=1.0, help="lightx2v蒸留LoRA強度")
    ap.add_argument("--no-distill", action="store_true",
                    help="蒸留LoRAを外す (--steps 20+ --cfg 3-5 とセットで)")
    ap.add_argument("--retarget", action="store_true",
                    help="骨格を参照キャラ体型へリターゲット (頭身差対策)")
    ap.add_argument("--no-draw-head", action="store_true",
                    help="頭キーポイントを描かない (大きいアニメ頭の髪破綻対策)")
    ap.add_argument("--enhance", action="store_true",
                    help="二段目: i2v low-noiseで低denoise再描画 (手指・顔補強)")
    ap.add_argument("--enhance-denoise", type=float, default=0.3)
    ap.add_argument("--composite", action="store_true",
                    help="ハイブリッド合成: アニメを実写背景へワークフロー内合成→低denoiseリファイン")
    ap.add_argument("--composite-denoise", type=float, default=0.3,
                    help="リファイン強度 (0.25=素直/0.4=照明なじみ強いが乖離リスク)")
    ap.add_argument("--comp-expand", type=int, default=0, help="合成マスク拡張px (灰漏れ注意)")
    ap.add_argument("--comp-feather", type=float, default=3.0, help="合成マスクのぼかし半径")
    ap.add_argument("--no-leftover-inpaint", action="store_true",
                    help="実写人物のはみ出し残余インペイントを無効化")
    ap.add_argument("--leftover-model", default="isnet-general-use",
                    help="実写人物マスクのrembgモデル (u2netは服の端を取り逃す)")
    ap.add_argument("--refine-relight", type=float, default=0.0,
                    help="リファインにrelight LoRAを載せる強度 (0=無効, 0.5-0.8目安)")
    ap.add_argument("--refine-char-lora", default=None,
                    help="リファインに挿すキャラLoRA (denoise引き上げ時の絵柄固定)")
    ap.add_argument("--refine-char-lora-strength", type=float, default=0.8)
    ap.add_argument("--no-fill-holes", action="store_true",
                    help="髪の隙間を実背景に透けさせる (要 --composite-denoise 0.4前後)")
    ap.add_argument("--matte", choices=["v1", "v2"], default="v1",
                    help="合成マット: v1=StableCharMatte(実績) / v2=差分マッティング(実験)")
    ap.add_argument("--env-light", type=float, default=0.0,
                    help="ライトラップ強度 0-1 (背景の大ボケをエッジ帯へscreen)")
    ap.add_argument("--env-cast", type=float, default=0.0,
                    help="背景色調のキャラへの転写強度 0-1 (ColorMatch mvgd)")
    ap.add_argument("--split-output", action="store_true",
                    help="AE用分離出力: fg(再生成領域RGBA)/bg(同領域を抜いた実写RGBA)/matte")
    ap.add_argument("--no-tail-clean", action="store_true",
                    help="tail連結フレームのグレー背景クリーニングを無効化 (長尺劣化対策)")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--no-matte", action="store_true", help="rembg/ProResを省略")
    ap.add_argument("--server", default="http://127.0.0.1:8188")
    args = ap.parse_args()

    if (args.chunk - 1) % 4 != 0:
        sys.exit("--chunk は 4n+1 にすること (77, 61, ...)")

    # 入力動画を ComfyUI/input へ
    video = Path(args.video).expanduser().resolve()
    input_dir = COMFY / "input"
    if video.parent != input_dir:
        dst = input_dir / video.name
        if not dst.exists():
            shutil.copy2(video, dst)
        video = dst
    args.video_name = video.name

    out_root = COMFY / "output" / args.run
    work = Path.home() / "vlog2anime_out" / args.run
    work.mkdir(parents=True, exist_ok=True)
    state_path = work / "state.json"
    state = json.loads(state_path.read_text()) if (args.resume and state_path.exists()) \
        else {"done": [], "offsets": {}}

    total = ffprobe_frames(video, args.fps)
    if args.max_frames:
        total = min(total, args.max_frames)
    n_chunks = 1
    covered = args.chunk
    while covered < total:
        covered += args.chunk - CM
        n_chunks += 1
    print(f"[plan] {total} frames @{args.fps}fps → {n_chunks} chunks of {args.chunk} (overlap {CM})")

    object_info = ui2api.http_json(f"{args.server}/object_info", timeout=60)
    base = build_base_prompt(args, object_info)
    if args.max_frames:
        # 検証時は頭だけロード (全チャンクで同値ならキャッシュ有効)
        base["13"]["inputs"]["frame_load_cap"] = total

    offset = 0
    t_start = time.time()
    for i in range(n_chunks):
        if i in state["done"]:
            offset = state["offsets"][str(i)]
            print(f"[chunk {i}] skip (done), next offset={offset}")
            continue
        # チャンク毎に一意のディレクトリ (同一パス使い回しはノードキャッシュ誤ヒットの恐れ)
        tail_dir = input_dir / f"{args.run}_tail" / f"{i:03d}"
        if i > 0:
            prev = chunk_frames(out_root, i - 1)
            if len(prev) < CM:
                sys.exit(f"chunk {i-1} の出力が不足 ({len(prev)}<{CM}) — 再実行を")
            if tail_dir.exists():
                shutil.rmtree(tail_dir)
            tail_dir.mkdir(parents=True, exist_ok=True)
            for j, f in enumerate(prev[-CM:]):
                shutil.copy2(f, tail_dir / f"tail_{j:02d}.png")
            if not args.no_tail_clean:
                # 継承ノイズのリセット: continue_motionは前チャンク末尾を「お手本」に
                # するため、グレー背景の残留ノイズがチャンク毎に複利増幅し、後半で
                # 背景ノイズ化→幻影キャラ断片が発現する。次チャンクへ渡す前に
                # キャラだけ抜いて純グレーへ貼り直し、連鎖を断つ (CPU ~2s/枚)
                clean_script = f"""
from pathlib import Path
from rembg import new_session, remove
from PIL import Image
sess = new_session("isnet-anime")
for f in sorted(Path("{tail_dir}").glob("*.png")):
    im = Image.open(f).convert("RGB")
    rgba = remove(im, session=sess)
    bg = Image.new("RGB", im.size, (219, 224, 226))
    bg.paste(rgba, mask=rgba.split()[3])
    bg.save(f)
"""
                subprocess.run([VENV_PY, "-c", clean_script], check=True)
        # 未完了チャンクの残骸を削除 (SaveImageは追記連番なので混在すると壊れる)
        for stale in (out_root / f"chunk_{i:03d}", out_root / f"chunk_{i:03d}_enh",
                      out_root / f"chunk_{i:03d}_cmp", out_root / f"chunk_{i:03d}_crude",
                      out_root / f"chunk_{i:03d}_fg", out_root / f"chunk_{i:03d}_bg",
                      out_root / f"chunk_{i:03d}_matte"):
            if stale.exists():
                shutil.rmtree(stale)
        off_eff = offset - (CM if i > 0 else 0)
        comp_len = None
        if args.composite and total - off_eff < args.chunk:
            comp_len = max(1, (total - off_eff - 1) // 4 * 4 + 1)
            print(f"[chunk {i}] 実写残{total - off_eff}フレーム → 合成系を{comp_len}にトリム")
        p = chunk_prompt(base, args, i, offset, tail_dir, comp_len)
        print(f"[chunk {i}/{n_chunks-1}] offset={offset} ...", flush=True)
        t0 = time.time()
        ui2api.run(args.server, p, wait=True, poll=5.0)
        got = len(chunk_frames(out_root, i))
        if got != args.chunk:
            sys.exit(f"chunk {i}: 期待{args.chunk}フレームに対し{got} — 中断 (再実行を)")
        # ノード仕様: i>0 は内部で offset-=CM してから length 生成 → 次 offset = offset-CM+length
        offset = (offset - (CM if i > 0 else 0)) + args.chunk
        state["done"].append(i)
        state["offsets"][str(i)] = offset
        state_path.write_text(json.dumps(state))
        print(f"[chunk {i}] {got} frames in {time.time()-t0:.0f}s, next offset={offset}")

    # --- 結合 (重複CMフレームはクロスフェード) ---
    def concat_seq(dir_name, suffix=None, prefer=None):
        """チャンク出力を連番化。重複CMフレームは前後チャンクの両レンダリングを
        クロスフェードして継ぎ目ジャンプを分散する (リファインパスがチャンク独立で
        走るため、単純dedupだと境界で差分が通常の3倍程度のポップになる)。"""
        from PIL import Image
        d = work / dir_name
        if d.exists():
            shutil.rmtree(d)  # 前回の残骸symlinkを一掃
        d.mkdir()
        n = 0
        for i in range(n_chunks):
            if suffix is not None:
                frames = chunk_frames(out_root, i, suffix)
            else:
                frames = (chunk_frames(out_root, i, "_cmp") if args.composite else None) \
                    or (chunk_frames(out_root, i, "_enh") if args.enhance else None) \
                    or chunk_frames(out_root, i)
            if i > 0 and n >= CM and len(frames) >= CM:
                # 出力済み末尾CM枚(前チャンク) × 今チャンク先頭CM枚 をブレンドで置換
                from PIL import ImageChops
                for j in range(CM):
                    idx = n - CM + j
                    dst = d / f"f_{idx:05d}.png"
                    a = Image.open(dst).convert("RGBA")
                    b = Image.open(frames[j]).convert("RGBA")
                    out = Image.blend(a, b, (j + 1) / (CM + 1))
                    if suffix == "_bg":
                        # bgの穴は積集合(アルファmax): 片方にしかキャラが無い領域は
                        # fgが半透明にしかならないため、bgを不透明で残す必要がある
                        out.putalpha(ImageChops.lighter(a.getchannel("A"),
                                                        b.getchannel("A")))
                    dst.unlink()
                    out.save(dst)
            for f in frames[(CM if i > 0 else 0):]:
                (d / f"f_{n:05d}.png").symlink_to(f)
                n += 1
                if n >= total:
                    break
            if n >= total:
                break
        return d, n

    seq_dir, k = concat_seq("frames")
    print(f"[concat] {k} frames → {seq_dir}")

    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(args.fps),
                    "-i", str(seq_dir / "f_%05d.png"),
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "16",
                    str(work / "raw.mp4")], check=True)
    print(f"[out] {work/'raw.mp4'}")

    if args.split_output and args.composite:
        # AE用分離出力: fg=再生成領域RGBA(ProRes4444) / bg=実写から同領域を抜いたRGBA / matte
        for suffix, name, codec in (
                ("_fg", "fg_prores4444.mov", ["-c:v", "prores_ks", "-profile:v", "4444",
                                              "-pix_fmt", "yuva444p10le"]),
                ("_bg", "bg_prores4444.mov", ["-c:v", "prores_ks", "-profile:v", "4444",
                                              "-pix_fmt", "yuva444p10le"]),
                ("_matte", "matte.mp4", ["-c:v", "libx264", "-pix_fmt", "yuv420p",
                                         "-crf", "12"])):
            d, n = concat_seq(f"frames{suffix}", suffix=suffix)
            if n == 0:
                print(f"[split] {suffix}: フレーム無し (旧チャンク流用?) — スキップ")
                continue
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(args.fps),
                            "-i", str(d / "f_%05d.png")] + codec + [str(work / name)],
                           check=True)
            print(f"[out] {work/name} ({n}fr)")

    if not args.no_matte and not args.composite:  # 合成モードは完成映像なのでマット不要
        rgba_dir = work / "rgba"
        rgba_dir.mkdir(exist_ok=True)
        print(f"[matte] rembg isnet-anime x{k} frames (CPU ~1-2s/frame)...", flush=True)
        matte_script = f"""
import sys
from pathlib import Path
from rembg import new_session, remove
from PIL import Image
sess = new_session("isnet-anime")
src = sorted(Path("{seq_dir}").glob("f_*.png"))
dst = Path("{rgba_dir}")
names = {{f.name for f in src}}
for old in dst.glob("f_*.png"):
    if old.name not in names:
        old.unlink()  # 尺が変わった時の残骸
for i, f in enumerate(src):
    o = dst / f.name
    if o.exists() and o.stat().st_mtime >= f.resolve().stat().st_mtime:
        continue  # 生成済みかつ元フレームより新しい
    remove(Image.open(f), session=sess).save(o)
    if i % 20 == 0:
        print(f"  {{i}}/{{len(src)}}", flush=True)
"""
        subprocess.run([VENV_PY, "-c", matte_script], check=True)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(args.fps),
                        "-i", str(rgba_dir / "f_%05d.png"),
                        "-c:v", "prores_ks", "-profile:v", "4444",
                        "-pix_fmt", "yuva444p10le",
                        str(work / "anime_alpha_prores4444.mov")], check=True)
        print(f"[out] {work/'anime_alpha_prores4444.mov'}")

    print(f"[done] total {time.time()-t_start:.0f}s → {work}")


if __name__ == "__main__":
    main()
