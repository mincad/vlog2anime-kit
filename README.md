# vlog2anime-kit

実写動画の人物を、参照画像のアニメキャラに置き換えるV2Vパイプライン（Wan 2.2 Animate / ComfyUI）。
グレー背景でキャラを生成（moveモード＝絵柄・ロングヘアがマスクに拘束されない）し、
クリーンプレート化した実写へワークフロー内合成、低denoiseリファインで照明・エッジ・時間整合を
モデルに吸収させる「ハイブリッド合成」方式。After Effects からカットを投げて自動往復する
ブリッジ＋ドッキングパネルつき。

Replace a person in live-action footage with an anime character (Wan 2.2 Animate + ComfyUI),
with an in-graph hybrid compositing pipeline and an After Effects round-trip bridge.

## 特徴

- **ハイブリッド合成**: moveモード生成 → 実写人物のクリーンプレート化（インペイント）→
  時間安定マット（[ComfyUI-AnimeRembg](https://github.com/mincad/ComfyUI-AnimeRembg)）→
  低denoiseリファイン（relight LoRA＋キャラLoRA対応）
- **長尺チャンク連結**: continue_motion＋クロスフェード結合、チャンク単位レジューム、
  tail clean（後半チャンクの背景ノイズ・幻影キャラの複利増幅を毎チャンクリセット）
- **環境光プリグレード**: 背景色調転写（ColorMatch mvgd）＋ライトラップを決定論的に前置し、
  リファインで焼き込み（チラつきゼロ）
- **AE用分離出力**: fg（キャラ＋再生成領域RGBA ProRes4444）/ bg（同領域を抜いた実写）/ matte
- **AEブリッジ**: 共有フォルダのウォッチャー（systemd）＋ ScriptUI ドッキングパネル。
  work area/選択レイヤーをワンクリックで投げ、進捗表示→完了で自動取込・配置
- **SCAIL-2安全合成（workflow only）**: SCAIL-2変換後、SAM3で元人物を全尺追跡し、
  MatAnyone2の生成キャラマットとunion。元人物coreを生成側100%で埋める汎用API workflow。
  個人キャラ資産や自動投入基盤を含まない。詳細は [`scail2_safe/`](scail2_safe/)。

## ⚠️ 環境依存について（重要）

**単一環境（NVIDIA DGX Spark / GB10 / aarch64 / 128GB統合メモリ / CUDA 13 / ComfyUI v0.24）で
開発・検証されています。** 他環境での動作は未検証です。特に:

- `run_long.py` は `~/ComfyUI` / `~/comfyui-env` のパス規約と、下記の具体的なモデルファイル名を前提
- ポーズ検出は onnxruntime **CPU** 実行前提（aarch64にGPU wheelが無いため。x86_64ならGPU化可）
- 生成解像度・チャンク長（77フレーム=Wanの学習窓81以内）・16fps はチューニング済みの定数
- VRAM/メモリ: 480p級で~40GB、720p級(--hd)で~85GBを観測（統合メモリ環境）。
  ディスクリートGPUでは offload 挙動が異なるはず

## 必要なもの

### モデル（ComfyUI models/ 配下）

| 種類 | ファイル | 入手元 |
|---|---|---|
| diffusion_models | `wan2.2_animate_14B_fp8_e4m3fn_scaled_KJ_v2.safetensors` | Kijai/WanVideo_comfy |
| diffusion_models | `wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors`（リファイン用） | Comfy-Org |
| text_encoders | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` | Comfy-Org |
| vae | `wan_2.1_vae.safetensors` | Comfy-Org |
| clip_vision | `clip_vision_h.safetensors` | Comfy-Org |
| loras | `lightx2v_I2V_14B_480p_cfg_step_distill_rank64_bf16.safetensors` | Kijai |
| loras | `WanAnimate_relight_lora_fp16.safetensors` | Kijai/Wan22_relight |
| loras | `wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors` | lightx2v |
| detection | `vitpose-l-wholebody.onnx`, `yolov10m.onnx` | JunkyByte/easy_ViTPose, Wan-AI |

### カスタムノード

- [ComfyUI-AnimeRembg](https://github.com/mincad/ComfyUI-AnimeRembg)（本キットの時間安定マット）
- [ComfyUI-KJNodes](https://github.com/kijai/ComfyUI-KJNodes)
- [ComfyUI-WanAnimatePreprocess](https://github.com/kijai/ComfyUI-WanAnimatePreprocess)
- VideoHelperSuite（VHS_LoadVideo）

### その他

- Python: `rembg`, `scipy`（ComfyUIのvenvへ）
- `ffmpeg`（ProRes 4444エンコード）
- AE連携を使う場合: DGX側にSamba共有、Windows側にAfter Effects 2024+

## 使い方

### 1. キャラ参照画像の準備

自分のキャラの全身立ち絵を用意し、**背景を生成時グレー(219,224,226)に差し替えた版**を
`ComfyUI/input/` に置く（白背景のままだと髪に白い房として混入する。rembgで抜いてグレーに載せる）。

### 2. 変換

```bash
python3 run_long.py --video <clip.mp4> --run <tag> --composite \
  --ref your_char_ref_grey.png --steps 10 \
  --composite-denoise 0.55 --refine-relight 1.0 \
  --comp-expand -2 --comp-feather 2 --env-cast 0.5 --env-light 0.5 \
  --prompt "anime style, cel shading, flat colors, <キャラの外見を正確に記述>, talking to the camera"
```

- `--hd` で720p級（品質↑・時間2.3倍）、`--landscape` で横長
- キャラLoRA（任意・推奨）: musubi-tuner で **Wan2.1 t2v-14B** に学習したものを
  `--char-lora` と `--refine-char-lora` に指定。**refと衣装・デザインが完全一致していること**
  （不一致LoRAは髪型・服のドリフトを引き起こす）。キャプションは「変わるもの
  （ポーズ/構図/背景）だけ」書き、髪色・服・画風は書かずトリガーに吸収させる
- 出力: `~/vlog2anime_out/<tag>/` に raw.mp4 / fg・bg ProRes4444 / matte.mp4

### 3. AEブリッジ（任意）

1. DGX側: `bridge/` を配置し、systemd user unit で `watcher.py` を常駐
   （`bridge/README_bridge.md` 参照）。Discord通知は `bridge/config.json` に
   `{"discord_webhook": "..."}` で任意設定
2. 共有: inbox/outbox をSamba等でWindowsへ公開
3. AE側: `ae/install.bat` を管理者実行 → AE再起動 → ウィンドウメニューから
   DGXBridge.jsx（ドッキング可能）。ブリッジフォルダを設定して「ワークエリアを送信」

## 運用の勘所

- **カットは5秒（77フレーム@16fps）以内に切る**と1チャンク完結＝継ぎ目なし・品質最良
- Wanの学習窓（81フレーム）を超える単発生成は品質が崩壊する（チャンク延長はしない）
- ETAはプリセット別の実測s/frameを自動学習（`bridge/stats.json`）

## License

MIT
