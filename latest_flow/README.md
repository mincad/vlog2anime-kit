# 最新の変換・合成フロー

人物置換の生成方式とキャラクターを固定せず、次の合成部分だけを再利用する構成です。
Drive watcher、参照画像、キャラクターLoRA、個人用promptは含みません。

```text
実写動画 ───────────────┬───────────────┐
                        │               │
                        ▼               ▼
キャラ生成動画 → SAM3 + MatAnyone2   LTX-2.3 Clean Plate
                        │               │
                        ▼               │
          人物presence / サイズgate     │
                        │               │
                        └──────┬────────┘
                               ▼
               人物領域だけClean Plateへ置換
                     ＋キャラクター合成
                               │
                               ▼
               safety matte限定1022 refine
                               │
                               ▼
             完成動画 / キャラRGBA / 背景動画
```

生成キャラクターが元人物より極端に大きいフレームや、元人物が画面外にいる間の
幻影キャラクターを除外します。背景生成は全画面へ適用せず、元人物マット内だけを
LTX Clean Plateから採用します。

## 必要なもの

- Python 3.10+
- `ffmpeg` / `ffprobe`
- `numpy` / `opencv-python-headless`
- ComfyUI
- ComfyUI-LTXVideo
- ComfyUI-MatAnyone
- SAM3対応ノード
- `ui2api.py`（リポジトリ直下）

モデル本体は含みません。既定ファイル名:

| 用途 | ファイル |
|---|---|
| LTX-2.3 | `ltx-2.3-22b-dev-fp8.safetensors` |
| LTX text encoder | `gemma_3_12B_it_fp8_scaled.safetensors` |
| LTX distilled LoRA | `ltx-2.3-22b-distilled-lora-384-1.1.safetensors` |
| Clean Plate IC-LoRA | `ltx-2.3-22b-ic-lora-clean-plate-1.0.safetensors` |
| SAM3 | `sam3.1_multiplex_fp16.safetensors` |
| refine UNet | `wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors` |
| refine LoRA | `wan2.2_i2v_A14b_low_noise_lora_rank64_lightx2v_4step_1022.safetensors` |

Clean Plate IC-LoRAは配布元で利用条件への同意が必要です。
モデル重みと外部カスタムノードは本リポジトリのMIT対象外で、それぞれの配布元条件に
従ってください。

## 0. 入力を揃える

全素材を同じfps・尺・解像度へ揃えます。横動画の例:

```bash
ffmpeg -i input.mp4 \
  -vf "fps=16,scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720" \
  -an -c:v libx264 -crf 12 -pix_fmt yuv420p source_16fps.mp4
```

Wan2.2 Animate、SCAIL-2などで、同じ尺・座標系のキャラクター動画
`character.mp4`を生成してください。キャラクター固有の設定は利用者側で指定します。

## 1. MatAnyone2を長尺分割実行

ComfyUI-Labを`:8189`で起動している例です。

```bash
python3 latest_flow/matanyone_long.py \
  --character character.mp4 \
  --real source_16fps.mp4 \
  --work work \
  --job sample \
  --width 1280 --height 720 \
  --safe-output work/safe.mp4 \
  --person-output work/person_matte.mp4 \
  --safety-output work/safety_matte.mp4 \
  --char-output work/char_matte.mp4 \
  --server http://127.0.0.1:8189
```

49フレーム・stride 46で分割し、MatAnyone2の長尺メモリ増加を避けます。

## 2. 出入り際と巨大キャラを除外

```bash
python3 latest_flow/gate_mattes_by_person.py \
  --person-matte work/person_matte.mp4 \
  --char-matte work/char_matte.mp4 \
  --safety-matte work/safety_matte.mp4 \
  --char-output work/char_matte_gated.mp4 \
  --safety-output work/safety_matte_gated.mp4 \
  --real source_16fps.mp4 \
  --safe-video work/safe.mp4 \
  --safe-output work/safe_gated.mp4 \
  --report work/presence_gate.json
```

既定はキャラ面積が元人物の2.3倍を超えるフレームを拒否し、8フレーム以内の検出抜けを
接続して、8フレーム未満の短い誤検出を除去します。

## 3. LTX-2.3 Clean Plateを生成

```bash
python3 latest_flow/clean_plate_long.py \
  --input source_16fps.mp4 \
  --output work/clean_plate.mp4 \
  --work work \
  --job sample \
  --width 1024 --height 576 \
  --server http://127.0.0.1:8188
```

49フレーム・stride 46で生成し、重複区間を線形ブレンドして全尺へ戻します。
場所固有の説明が必要なら、`clean_plate_ltx.py`の`--positive`を指定してください。

## 4. Clean Plateとキャラクターを合成

```bash
python3 latest_flow/clean_plate_composite.py \
  --real source_16fps.mp4 \
  --plate work/clean_plate.mp4 \
  --character character.mp4 \
  --person-matte work/person_matte.mp4 \
  --char-matte work/char_matte_gated.mp4 \
  --person-expand 16 --person-feather 16 \
  --char-feather 2 \
  --width 1280 --height 720 \
  --output work/composite.mp4
```

元人物マット外は実写をピクセル保持します。元人物領域だけClean Plateへ置換し、その上へ
MatAnyone2のキャラクターを合成します。

## 5. 任意: safety matte限定refine

```bash
python3 latest_flow/refine_safe_1022.py \
  --video work/composite.mp4 \
  --mask work/safety_matte_gated.mp4 \
  --output work/result.mp4 \
  --width 1280 --height 720 \
  --prompt "your character and style prompt" \
  --char-lora your_character.safetensors \
  --char-lora-strength 0.6 \
  --server http://127.0.0.1:8188
```

`--char-lora`は任意です。背景はマスク外で元映像へ戻すため、refineによる背景ドリフトを
残しません。

## 6. AE用に前景・背景を分離

```bash
python3 latest_flow/export_ae_layers.py \
  --character work/result.mp4 \
  --char-matte work/char_matte_gated.mp4 \
  --foreground-output work/fg_prores4444.mov \
  --real source_16fps.mp4 \
  --plate work/clean_plate.mp4 \
  --person-matte work/person_matte.mp4 \
  --background-output work/bg_prores4444.mov
```

- `fg_prores4444.mov`: キャラクターのみ、ProRes 4444 alpha付き
- `bg_prores4444.mov`: 人物領域だけClean Plateへ置換した不透明背景

## QC

人物保護マットが元人物を覆っているか検査:

```bash
python3 scail2_safe/validate_masks.py \
  --person-matte work/person_matte.mp4 \
  --safety-matte work/safety_matte.mp4
```

Clean Plateに人物が残ったかSAM3で検査する場合は
`clean_plate_qc.py`を使います。
