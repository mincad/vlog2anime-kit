# vlog2anime bridge — AE(Windows) ⇄ DGX ラウンドトリップ

Windows の AE パネルが INBOX にジョブを置くと、DGX 側の watcher が
`run_long.py` を直列実行し、結果を OUTBOX に返す。

```
~/vlog2anime/bridge/
├── watcher.py        # 常駐ウォッチャ (systemd user unit: vlog2anime-bridge)
├── presets.json      # プリセット名 → run_long 引数 + プロンプト
├── inbox/            # AE → DGX  (ジョブ投入)
│   └── <job>/
│       ├── clip.mov      # 1) 最初に置く (名前は job.json の "clip" と一致させる)
│       ├── job.json      # 2) 次に置く
│       └── submit.flag   # 3) 最後に置く (空ファイルでよい) ← これが投入合図
└── outbox/           # DGX → AE  (結果)
    └── <job>/
        ├── status.json   # queued → running(チャンク進捗) → done|error
        ├── log.txt       # run_long の全stdout (追記)
        ├── raw.mp4 / fg_prores4444.mov / bg_prores4444.mov / matte.mp4
        └── done.flag     # ★最後に書かれる。AE はこれをポーリングすればよい
```

## Windows からのアクセス (トランスポート)

DGX は samba 稼働済みで `[<your-share>]`(= 共有ディレクトリ, 書込可, ユーザー `<user>`) を公開している。**追加セットアップ不要**。AE パネルは:

- INBOX  = `\\<DGXのIP>\<your-share>\vlog2anime\bridge\inbox`
- OUTBOX = `\\<DGXのIP>\<your-share>\vlog2anime\bridge\outbox`

を UNC 直叩き (またはドライブレター割当) すればよい。認証は samba ユーザー `<user>` (パスワードは `sudo smbpasswd <user>` で設定したもの)。

## ジョブ投入の作法 (AE 側)

1. `inbox/<job>/` を作る。`<job>` 名は英数と `._-` 推奨 (それ以外は `_` に置換される)
2. `clip.mov` を書き込む (コピー完了まで watcher は動かない)
3. `job.json` を書き込む
4. **`submit.flag` を最後に書く** — これが投入完了のセンチネル

センチネル方式が正。フォールバックとして submit.flag が無い場合でも
job.json の mtime が 10 秒以上変化しなければ ready とみなす (手動投入用)。

同名ジョブの再投入は不可 (outbox に done/error の status.json が残っている限り
スキップされる)。やり直すときは **新しいジョブ名にする**か、outbox 側の
`<job>/status.json` を消す (後者は `~/vlog2anime_out/bridge_<job>/state.json` が
残っていれば `--resume` 相当で続きから走る)。

## job.json スキーマ

```json
{
  "preset": "default",          // presets.json のキー。省略時 default
  "clip": "clip.mov",             // ジョブフォルダ内の動画ファイル名
  "orientation": "auto",          // "auto" | "portrait" | "landscape"
                                  //   auto = ffprobe で判定 (幅>高さ → landscape)
                                  //   portrait=480x832 / landscape=1024x576
  "fps": 16,                      // 入出力fps (Wanネイティブは16)
  "max_frames": 0,                // >0 なら先頭Nフレームのみ (スモークテスト用)
  "prompt_extra": "",             // プリセットのプロンプト末尾に ", " 区切りで追記
  "overrides": {}                 // 上級者向け: run_long 引数を生で上書き
                                  //   例 {"steps": 8, "composite_denoise": 0.35}
                                  //   キーは presets.json の args と同形式
                                  //   (アンダースコア形式, bool はフラグ化)
}
```

必須は実質なし (全て既定あり)。最小のジョブは `{}` でも動く
(preset=default, clip=clip.mov, orientation=auto)。

## status.json

```json
{
  "state": "queued|running|done|error",
  "chunk": 2,            // 現在 or 最後に完了したチャンク番号 (0始まり)
  "chunks": 7,           // 総チャンク数
  "frames_done": 149,    // 完了フレーム数 (概算)
  "frames_total": 464,
  "eta_sec": 850,        // 残りチャンク × 実測平均チャンク時間
  "started": 1770000000.0,   // epoch秒
  "updated": 1770000123.4,
  "error": null          // error時: メッセージ + log末尾50行
}
```

失敗時は自動で **1回だけ `--resume` 付きリトライ** (DGXハードハング・一過性
エラー対策)。それでも落ちたら state=error。

## プリセット (presets.json)

| 名前 | 内容 |
|---|---|
| `default` | 標準構成 (steps10, composite, 環境光プリグレード, split-output) |
| `default_fast` | 同上の steps 6 版。ラフ確認用 |

プリセット追加は presets.json に `{"prompt": "...", "args": {...}}` を足すだけ
(watcher 再起動不要 — ジョブごとに読み直す)。

## 運用

```bash
systemctl --user status vlog2anime-bridge     # 状態
journalctl --user -u vlog2anime-bridge -f     # ログ追尾
systemctl --user restart vlog2anime-bridge    # 再起動 (実行中ジョブは requeue され
                                              #  state.json があれば --resume で続きから)
```

- GPU ジョブは常に **1本直列・FIFO** (submit.flag の mtime 順)
- ジョブ開始前に ComfyUI (:8188) をヘルスチェック。落ちていれば
  `systemctl --user start comfyui` して最大3分待つ
- 完了時に config.json の discord_webhook へ短報 (best-effort,
  失敗してもジョブには影響しない)
- 中間生成物は従来どおり `~/vlog2anime_out/bridge_<job>/` と
  `~/ComfyUI/output/bridge_<job>/` に残る (outbox へはハードリンク配置)。
  ディスクが逼迫したら古い `bridge_*` を消してよい
- クリップは `~/ComfyUI/input/bridge_<job>_<clip名>` に一意名でコピーされる
  (run_long は同名既存を上書きしない仕様のため watcher 側で回避)
