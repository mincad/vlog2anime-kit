#!/usr/bin/env python3
"""fix_bg_alpha.py — 生成済み _bg PNG のアルファを matte からハードエッジで再構築する。

bg/fg 両側フェザーだと重ねた時に境界へ透け帯ができる (m + (1-m)^2 < 1)。
正解: bg の穴 = matte の二値化をエロードした一回り小さいハードマスク。
fg の完全不透明域が穴を確実に覆う。

使い方: python3 fix_bg_alpha.py <run名> [--erode 8]
  ~/ComfyUI/output/<run>/chunk_XXX_bg/*.png のアルファを
  chunk_XXX_matte/*.png (連番対応) から書き直し、
  ~/vlog2anime_out/<run>/bg_prores4444.mov を再エンコードする。
"""
import argparse
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageFilter


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run")
    ap.add_argument("--erode", type=int, default=8, help="穴の縮小px (fgフェザー幅より大きく)")
    ap.add_argument("--fps", type=int, default=16)
    args = ap.parse_args()

    out_root = Path.home() / "ComfyUI/output" / args.run
    work = Path.home() / "vlog2anime_out" / args.run
    k = args.erode * 2 + 1  # MinFilterは奇数カーネル

    bg_dirs = sorted(out_root.glob("chunk_*_bg"))
    if not bg_dirs:
        sys.exit(f"chunk_*_bg が見つからない: {out_root}")
    fixed = 0
    for bg_dir in bg_dirs:
        matte_dir = bg_dir.parent / bg_dir.name.replace("_bg", "_matte")
        bgs = sorted(bg_dir.glob("*.png"))
        mattes = sorted(matte_dir.glob("*.png"))
        if len(bgs) != len(mattes):
            sys.exit(f"{bg_dir.name}: bg {len(bgs)}枚 vs matte {len(mattes)}枚 — 不整合")
        for bg_f, m_f in zip(bgs, mattes):
            m = Image.open(m_f).convert("L")
            # 穴はfgがほぼ不透明(>0.9)な領域だけ。半透明領域(髪の透け等)はbgを残して
            # fgのアルファ合成に任せる (127閾値だと半透明帯まで穴になり透け帯が残る)
            hole = m.point(lambda v: 255 if v > 230 else 0).filter(ImageFilter.MinFilter(k))
            im = Image.open(bg_f).convert("RGBA")
            im.putalpha(hole.point(lambda v: 255 - v))
            im.save(bg_f)
            fixed += 1
        print(f"[fix] {bg_dir.name}: {len(bgs)}枚", flush=True)
    print(f"[fix] 計{fixed}枚のアルファを再構築 (erode={args.erode}px)")

    # 連結symlink (frames_bg) は既存のものをそのまま使える (中身のPNGを書き換えたので)
    seq = work / "frames_bg"
    if seq.is_dir() and any(seq.iterdir()):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(args.fps),
                        "-i", str(seq / "f_%05d.png"),
                        "-c:v", "prores_ks", "-profile:v", "4444",
                        "-pix_fmt", "yuva444p10le",
                        str(work / "bg_prores4444.mov")], check=True)
        print(f"[out] {work / 'bg_prores4444.mov'} 再エンコード完了")
    else:
        print(f"[skip] {seq} が無い/空 — ラン完了後にもう一度実行を")


if __name__ == "__main__":
    main()
