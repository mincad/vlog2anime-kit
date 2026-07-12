# DGXBridge — インストールと設定 (Windows / AE 2024・2025)

実写クリップを DGX の vlog2anime パイプライン(Wan2.2 Animate)へ共有フォルダ経由で送り、
完成した fg/bg/matte/raw を AE プロジェクトへ自動で取り込むドッキングパネル。
**実機未検証**（LIMITATIONS.md を先に読むこと）。

## 1. パネルの設置

`DGXBridge.jsx` を以下へコピー（AE のバージョンごと）:

```
C:\Program Files\Adobe\Adobe After Effects 2025\Support Files\Scripts\ScriptUI Panels\DGXBridge.jsx
C:\Program Files\Adobe\Adobe After Effects 2024\Support Files\Scripts\ScriptUI Panels\DGXBridge.jsx
```

※ MVKit の `install.bat` は `src\MVK_*.jsx` のみコピーするので、このファイルは手動で。
AE を再起動 → **[ウィンドウ] メニュー最下部**に「DGXBridge.jsx」が出る。

## 2. スクリプトのファイルアクセス許可（必須）

[編集] → [環境設定] → [スクリプトとエクスプレッション] で
**「スクリプトによるファイルへの書き込みとネットワークへのアクセスを許可」を ON**。
これが OFF だと共有フォルダへの書き込み・設定保存が全て失敗する。

## 3. ブリッジフォルダ

DGX 側で Samba 共有された作業フォルダを指定する。パネル上部の欄に直接入力するか「参照」で選択。

- UNC 推奨: `\\DGX\vlog2anime`
- ドライブレター割当でも可: `Z:\vlog2anime`
  （AE を管理者権限で起動しているとユーザーセッションのネットワークドライブが
  見えないことがある → その場合は UNC にする）

フォルダ構成（DGX 側 watcher との契約）:

```
<bridgePath>/
  inbox/                     ← AE が投函
    ae_20260712_143000_mycomp/
      clip.avi (または clip.mov)
      job.json               ← {"preset","clip","orientation","fps":16,"max_frames","prompt_extra"}
      submit.flag            ← ★最後に書かれる。watcher はこれを ready 信号にする
  outbox/                    ← DGX が出力
    ae_20260712_143000_mycomp/
      status.json            ← 進捗 {"state","chunk","chunks","eta_min","message"}
      fg_prores4444.mov / bg_prores4444.mov / matte.mp4 / raw.mp4
      done.flag              ← ★全出力が書き終わってから最後に置くこと
      error.flag             ← 失敗時（任意。status.json の state:"error"/"failed" でも検出する）
  presets.json               ← {"default": {...}, "another_preset": {...}} キーのみ使用
```

設定は `app.settings`（AE の環境設定ファイル）に保存され、次回起動時に復元される。
ジョブ ID も保存されるので、パネルを開き直せば処理中ジョブのポーリングを再開する。

## 4. 出力モジュールテンプレート（クリップの書き出し形式）

レンダリング時、出力モジュールテンプレートを次の優先順で探して適用する:

1. **`DGXBridge`** という名前のユーザー定義テンプレート → ファイル名 `clip.mov`
2. `Lossless` / `ロスレス圧縮`（AE 標準。Windows では AVI コンテナ） → `clip.avi`
3. どれも無ければ既定の出力モジュールのまま → `clip.avi` と命名

**推奨**: QuickTime (アニメーション or Apple ProRes 422) の出力モジュールテンプレートを
作って `DGXBridge` と命名しておく。
作り方: レンダーキューで出力モジュールの設定を開き形式を QuickTime に → 出力モジュール
プルダウン横の「テンプレートを作成」→ 名前を `DGXBridge`。

**DGX 側の注意**: クリップの実ファイル名（拡張子含む）は `job.json` の `"clip"` に
記録される。watcher は `clip.mov` 決め打ちにせず **`job.json` の `clip` を読むこと**
（Lossless テンプレートだと `clip.avi` になるため）。ffmpeg はどちらも読める。

## 5. 使い方

1. コンポでワークエリアを変換したい範囲に設定 → **[ワークエリアを送信]**
   （またはレイヤーを 1 つ選択 → **[選択レイヤーを送信]**。レイヤーのイン/アウト区間を
   単体でテンポラリコンポ経由レンダリングする。親子付け・トラックマットは運ばれない）
2. レンダリングは同期実行（AE 標準の進捗ダイアログが出る）。完了後に job.json →
   submit.flag の順で投函される。
3. パネルが 5 秒ごとに `outbox/<jobid>/status.json` を読んで一覧を更新。
4. `done.flag` を検出すると自動で取り込み:
   - 4 ファイルをプロジェクトビン **DGX/<jobid>** へ読み込み
   - `fg_prores4444.mov` はソースコンポの**最前面レイヤー**として、送信時の
     ワークエリア開始（レイヤー送信時はイン点）に頭を合わせて配置
   - bg / matte / raw はビンに置くだけ
5. 取り込みに失敗した場合はジョブを選択して **[結果を読み込み]** で再試行。

## 6. スモークテスト手順（初回）

1. `最大フレーム` を **61** にして数秒のワークエリアで送信（DGX 側で約 3 分）
2. inbox にクリップ・job.json・submit.flag が揃っているか DGX 側で確認
3. done 後の自動取り込みと fg レイヤーの位置合わせを確認
4. 問題があれば `DGXBridge.jsx` 末尾の「要実機確認リスト」を上から順に確認
