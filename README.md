# vlog2anime-kit

実写動画の人物を参照画像のアニメキャラクターへ変換し、元人物を露出させずに
実写背景へ戻すためのComfyUIワークフロー集です。

現在の推奨経路は **Wan2.2 Animate/SCAIL-2でキャラ生成 → SAM3＋MatAnyone2 →
人物presence gate → LTX-2.3 Clean Plate → マスク限定refine** です。
キャラクター固有の参照画像・プロンプト・LoRA、モデル本体、Drive watcherは含みません。

## 現在の推奨ワークフロー

```text
実写動画 + キャラ参照画像
          │
          ▼
 Wan2.2 Animate / SCAIL-2でキャラ変換
          │
          ├─ SAM3で元人物を追跡
          └─ MatAnyone2で生成キャラをマット化
                         │
                         ▼
         人物不在・巨大キャラフレームをgate
                         │
        ┌────────────────┴───────────────┐
        ▼                                ▼
 LTX-2.3 Clean Plate              キャラクターマット
        └────────────────┬───────────────┘
                         │
                         ▼
       人物領域だけ背景置換 → キャラ合成
                         │
                         ▼
      safety matte限定refine → AE用FG/BG分離
```

生成キャラが元人物より小さい場合や少し位置がずれた場合でも、元人物の中心領域では
実写ピクセルを選択しません。

最新版の実行順は[`latest_flow/README.md`](latest_flow/README.md)を参照してください。
従来のSCAIL-2安全合成のみを使う場合は
[`scail2_safe/README.md`](scail2_safe/README.md)を参照してください。

## SCAIL-2単体fallbackの最短手順

### 1. 入力動画を16fpsへ変換

横動画の例です。

```bash
ffmpeg -i input.mp4 \
  -vf "fps=16,scale=896:512:force_original_aspect_ratio=increase,crop=896:512" \
  -an -c:v libx264 -crf 12 -pix_fmt yuv420p \
  ~/ComfyUI/input/source_16fps.mp4

cp reference.png ~/ComfyUI/input/reference.png
```

### 2. SCAIL-2でキャラクター変換

```bash
cd scail2_safe

python3 scail_convert.py \
  --video source_16fps.mp4 \
  --ref reference.png \
  --prompt "anime character, hand-drawn linework, flat colors" \
  --negative "photorealistic, 3d render, extra people" \
  --length 81 --segments 1 \
  --width 896 --height 512
```

生成された `*_full_*.mp4` をComfyUIのinputディレクトリへ移します。

### 3. 元人物を保護して実写背景へ合成

```bash
python3 safe_composite.py \
  --generated-video generated_full.mp4 \
  --real-video source_16fps.mp4 \
  --frames 81 --width 896 --height 512
```

主な出力:

- `*_comp_*.mp4` — 完成合成
- `*_character_matte_*.mp4` — 生成キャラクターマット
- `*_person_matte_*.mp4` — 元人物マット
- `*_safety_matte_*.mp4` — 最終保護領域

### 4. 人物保護を検査

```bash
python3 validate_masks.py \
  --person-matte output_person_matte.mp4 \
  --safety-matte output_safety_matte.mp4
```

`protection_leak_pixels`と`protection_leak_ratio`をJSONで返します。

## 解像度

| 向き | 標準 | 高解像度例 |
|---|---:|---:|
| 横 | 896×512 | 1216×704 |
| 縦 | 512×896 | 704×1216 |

生成動画と実写動画は、同じfps・尺・解像度・画角へ揃えてください。
`--length`は `4n+1`（49 / 61 / 77 / 81など）、最大81を推奨します。

## SCAIL-2単体fallbackに必要なもの

### ComfyUI

新しいComfyUIに含まれる以下のノードを使用します。

- `WanSCAILToVideo`
- `SCAIL2ColoredMask`
- `SAM3_Detect`
- `SAM3_VideoTrack`
- `LoadVideo` / `CreateVideo` / `SaveVideo`

追加カスタムノード:

- [ComfyUI-MatAnyone](https://github.com/FuouM/ComfyUI-MatAnyone)

コマンドライン側では `python3`、`ffmpeg`、`ffprobe` を使用します。

### モデル

モデルやLoRAの重みはこのリポジトリに含まれません。既定のファイル名は以下です。
すべてCLI引数で変更できます。

| 種類 | 既定ファイル名 |
|---|---|
| SCAIL-2 diffusion | `wan2.1_14B_SCAIL_2_fp8_scaled.safetensors` |
| SCAIL-2 DPO LoRA | `wan2.1_SCAIL_2_DPO_lora_bf16.safetensors` |
| 6-step蒸留LoRA | `lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors` |
| SAM3 | `sam3.1_multiplex_fp16.safetensors` |
| text encoder | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` |
| VAE | `wan_2.1_vae.safetensors` |
| CLIP Vision | `clip_vision_h.safetensors` |
| MatAnyone2 | `matanyone2.pth` |

キャラクターLoRAは任意です。利用者自身のLoRAを使う場合のみ
`--char-lora your_character.safetensors`を指定します。

## 安全合成の仕組み

安全合成は元人物マットを3段階に拡張します。

1. 外周: 生成映像を33%混ぜる補完帯
2. 中間: 生成映像を67%混ぜる補完帯
3. 元人物の中心＋生成キャラ領域: 生成映像100%

最終マスクは `dilate(元人物) ∪ 生成キャラ`。背景の大部分は元の実写をそのまま使い、
元人物が存在した領域だけは生成側で確実に埋めます。

## リポジトリ構成

| パス | 内容 | 推奨度 |
|---|---|---|
| `latest_flow/` | Clean Plate・長尺MatAnyone2・gate・refine・AE分離 | **推奨** |
| `scail2_safe/` | SCAIL-2変換・安全合成・QC | 推奨fallback |
| `run_long.py` | 旧Wan2.2 Animate長尺変換 | Legacy |
| `workflows/` | 旧Wan2.2 Animateの編集用workflow | Legacy |
| `bridge/` | 旧共有フォルダ監視ブリッジ | Legacy |
| `ae/` | 旧After Effectsパネル | Legacy |

旧Wan2.2 Animate経路は互換用に残しています。新規利用では`latest_flow/`を推奨します。

## 制限事項

- SCAIL-2の全画面出力は背景も再生成します。完成版には必ず安全合成後の映像を使ってください。
- `--seed-frame`には生成キャラ全身が確認できるフレームを選んでください。
- 81フレームを超える動画は `--segments` で延長します。ショット単位で分割した方が安定します。
- 必要VRAM・速度・利用可能な精度はGPU、モデル形式、ComfyUI設定で大きく変わります。
- 公開コードは特定キャラクターの同一性を保証しません。必要に応じて参照画像、プロンプト、任意LoRAを調整してください。

## ライセンス

[MIT License](LICENSE)

MITの対象は本リポジトリ内のコードです。モデル重みと外部カスタムノードには、
それぞれの配布元ライセンス・利用条件が適用されます。
