# SCAIL-2安全キャラクター置換

実写人物を参照キャラクターへ変換し、元人物を露出させず実写背景へ戻すための
ComfyUI APIワークフロービルダーです。特定キャラクターの参照画像・プロンプト・LoRAや、
自動投入基盤には依存しません。

```text
実写動画 + キャラ参照画像
              │
              ▼
       SCAIL-2フルフレーム生成
              │
              ├── 生成キャラマット（SAM3 → MatAnyone2）
              └── 元人物マット（SAM3全尺追跡）
                            │
                            ▼
       safety mask = 元人物の拡張マット ∪ 生成キャラマット
                            │
                            ▼
              mask内は生成映像 / 外側は実写背景
```

## 公開物に含まれないもの

- モデル、checkpoint、LoRAの重み
- キャラクター参照画像
- キャラクター固有プロンプト
- マシン固有のservice、IP、絶対パス

キャラクターLoRAは任意です。使用する場合だけ、ユーザー自身のファイル名を
`--char-lora`へ渡します。

## 必要なComfyUI機能

- 新しいComfyUIのSCAIL-2 / SAM3ノード
  - `WanSCAILToVideo`
  - `SCAIL2ColoredMask`
  - `SAM3_Detect` / `SAM3_VideoTrack`
- [ComfyUI-MatAnyone](https://github.com/FuouM/ComfyUI-MatAnyone)
- `LoadVideo` / `SaveVideo` / `CreateVideo`
- `ffmpeg` / `ffprobe`（QCと前処理用）

使用するモデル名はすべてCLIで変更できます。既定値は以下です。

| 種類 | 既定ファイル名 |
|---|---|
| SCAIL-2 diffusion | `wan2.1_14B_SCAIL_2_fp8_scaled.safetensors` |
| SCAIL-2 DPO LoRA | `wan2.1_SCAIL_2_DPO_lora_bf16.safetensors` |
| 6-step distillation LoRA | `lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors` |
| SAM3 | `sam3.1_multiplex_fp16.safetensors` |
| text encoder | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` |
| VAE | `wan_2.1_vae.safetensors` |
| CLIP Vision | `clip_vision_h.safetensors` |
| MatAnyone2 | `matanyone2.pth`（ComfyUI-MatAnyone側） |

## 1. 入力を16fpsへ揃える

動画をComfyUIのinputディレクトリへ置きます。生成動画と実写動画は同じfps、尺、
画角にしてください。

```bash
ffmpeg -i input.mp4 -vf "fps=16,scale=896:512:force_original_aspect_ratio=increase,crop=896:512" \
  -an -c:v libx264 -crf 12 -pix_fmt yuv420p ~/ComfyUI/input/source_16fps.mp4
cp reference.png ~/ComfyUI/input/reference.png
```

縦動画なら例として `--width 512 --height 896` を使用します。

## 2. SCAIL-2変換

```bash
python3 scail_convert.py \
  --video source_16fps.mp4 \
  --ref reference.png \
  --prompt "anime character, hand-drawn linework, flat colors" \
  --negative "photorealistic, 3d render, extra people" \
  --length 81 --segments 1 \
  --width 896 --height 512
```

- `--length`は `4n+1`、最大81を推奨します。
- 長尺は `--segments` を増やします。各区間は前区間の末尾5フレームを
  アンカーとして延長されます。
- 任意のキャラクターLoRAは `--char-lora your_character.safetensors`。
- `--dry` はComfyUIへ送らずAPI graph JSONをstdoutへ出します。

生成された `*_full_*.mp4` をComfyUIのinputへ移します。

## 3. 元人物を保護して合成

```bash
python3 safe_composite.py \
  --generated-video generated_full.mp4 \
  --real-video source_16fps.mp4 \
  --frames 81 --width 896 --height 512
```

4本出力されます。

- `*_comp_*.mp4` — 最終合成
- `*_character_matte_*.mp4` — 生成キャラクターマット
- `*_person_matte_*.mp4` — 元人物マット
- `*_safety_matte_*.mp4` — 最終保護領域

合成は3段階です。

1. 元人物マット外周へ生成側33%の補完帯
2. 中間帯へ生成側67%の補完帯
3. 元人物の中心と生成キャラ領域は生成側100%

このため生成キャラが元人物より小さい、または少し位置がずれても、元人物の中心から
実写ピクセルを選択しません。

## 4. 保護マットQC

```bash
python3 validate_masks.py \
  --person-matte output_person_matte.mp4 \
  --safety-matte output_safety_matte.mp4
```

`protection_leak_pixels`と`protection_leak_ratio`をJSONで返します。既定では圧縮誤差を
考慮し、漏れ率 `0.0001` を超えるとexit code 2です。

## 注意

- SCAIL-2の全画面出力は背景も再生成します。必ず安全合成後の映像を完成版に使います。
- `--seed-frame`にはキャラ全身が確認できるフレームを選びます。
- 複数人物では`--person-indices`を空にすると検出人物をすべて保護します。
- マット動画をH.264で保存するとQCにわずかな圧縮誤差が入ります。可能なら可逆圧縮を使ってください。
