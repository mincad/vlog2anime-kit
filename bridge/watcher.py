#!/usr/bin/env python3
"""vlog2anime bridge watcher — AE(Windows) ⇄ DGX ラウンドトリップの DGX 側。

INBOX を5秒ごとにポーリングし、`<job>/clip.mov + job.json (+ submit.flag)` を
検出したら run_long.py を直列実行 (GPUジョブは同時1本, FIFO)。
進捗は OUTBOX/<job>/status.json、完了物は OUTBOX/<job>/ に配置し、
最後に done.flag を書く (AE 側はこれをポーリング)。

詳細は README_bridge.md 参照。systemd user unit: vlog2anime-bridge.service
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

BRIDGE = Path(__file__).resolve().parent
INBOX = BRIDGE / "inbox"
OUTBOX = BRIDGE / "outbox"
PRESETS = BRIDGE / "presets.json"
RUN_LONG = BRIDGE.parent / "run_long.py"
COMFY_INPUT = Path.home() / "ComfyUI" / "input"
OUT_ROOT = Path.home() / "vlog2anime_out"
SERVER = "http://127.0.0.1:8188"
POLL = 5.0            # inbox ポーリング間隔 (秒)
STABLE_SEC = 10.0     # submit.flag 無しジョブの job.json 安定判定
CHUNK_OVERLAP = 5     # run_long の CM と一致させる
RESULT_FILES = ("raw.mp4", "fg_prores4444.mov", "bg_prores4444.mov",
                "matte.mp4", "anime_alpha_prores4444.mov")

# --- Discord 通知 (best-effort, 任意設定) ---
# bridge/config.json に {"discord_webhook": "https://discord.com/api/webhooks/..."}
# を置くと完了/失敗を短報する。無ければ通知なし。
CONFIG_PATH = Path(__file__).parent / "config.json"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def write_json_atomic(path: Path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1))
    os.replace(tmp, path)


class Status:
    """outbox/<job>/status.json の管理。"""

    def __init__(self, job_out: Path):
        self.path = job_out / "status.json"
        self.d = {"state": "queued", "chunk": None, "chunks": None,
                  "frames_done": 0, "frames_total": None, "eta_sec": None,
                  "started": None, "updated": time.time(), "error": None}
        if self.path.exists():
            try:
                self.d.update(json.loads(self.path.read_text()))
            except Exception:
                pass

    def set(self, **kw):
        self.d.update(kw)
        self.d["updated"] = time.time()
        # AEパネルは eta_min を表示する (契約: DGXBridge.jsx statusToText)
        eta = self.d.get("eta_sec")
        self.d["eta_min"] = (max(1, round(eta / 60)) if eta else 0) if eta is not None else None
        write_json_atomic(self.path, self.d)


def discord_notify(text):
    """config.json の discord_webhook へ短報。未設定なら何もしない。失敗しても無視。"""
    try:
        cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
        url = cfg.get("discord_webhook")
        if not url:
            return
        req = urllib.request.Request(
            url, data=json.dumps({"content": text[:1900]}).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "vlog2anime-bridge/1.0"})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:  # noqa: BLE001 — 通知はジョブを絶対に落とさない
        log(f"discord notify failed (ignored): {e}")


def comfy_healthy():
    try:
        urllib.request.urlopen(f"{SERVER}/system_stats", timeout=5).read()
        return True
    except Exception:
        return False


def ensure_comfy():
    """ComfyUI が落ちていたら user unit を起こして最大3分待つ。"""
    if comfy_healthy():
        return True
    log("ComfyUI down — starting user unit comfyui ...")
    subprocess.run(["systemctl", "--user", "start", "comfyui"], check=False)
    t0 = time.time()
    while time.time() - t0 < 180:
        if comfy_healthy():
            log("ComfyUI is up")
            return True
        time.sleep(5)
    return False


def probe_orientation(clip: Path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", str(clip)],
        timeout=60).decode().strip().split(",")
    w, h = int(out[0]), int(out[1])
    return "landscape" if w > h else "portrait"


def sanitize(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def build_cmd(job_name, job, clip_in_input: Path):
    presets = json.loads(PRESETS.read_text())
    preset_name = job.get("preset", "default")
    if preset_name not in presets:
        raise ValueError(f"unknown preset '{preset_name}' "
                         f"(available: {', '.join(presets)})")
    preset = presets[preset_name]
    args = dict(preset.get("args", {}))
    args.update(job.get("overrides", {}))       # 生 run_long 引数 (上級者向け)

    prompt = preset.get("prompt", "")
    extra = (job.get("prompt_extra") or "").strip()
    if extra:
        prompt = f"{prompt}, {extra}" if prompt else extra

    orientation = job.get("orientation", "auto")
    if orientation not in ("auto", "portrait", "landscape"):
        raise ValueError(f"orientation must be auto|portrait|landscape, got {orientation!r}")
    if orientation == "auto":
        orientation = probe_orientation(clip_in_input)

    cmd = [sys.executable, "-u", str(RUN_LONG),
           "--video", str(clip_in_input),
           "--run", f"bridge_{job_name}",
           "--fps", str(int(job.get("fps", 16)))]
    if prompt:
        cmd += ["--prompt", prompt]
    if orientation == "landscape":
        cmd += ["--landscape"]
    mf = int(job.get("max_frames", 0) or 0)
    if mf > 0:
        cmd += ["--max-frames", str(mf)]
    for k, v in args.items():
        flag = "--" + k.replace("_", "-")
        if isinstance(v, bool):
            if v:
                cmd.append(flag)
        else:
            cmd += [flag, str(v)]
    return cmd, orientation, preset_name


PLAN_RE = re.compile(r"\[plan\] (\d+) frames @\d+fps .*?(\d+) chunks of (\d+)")
CHUNK_START_RE = re.compile(r"\[chunk (\d+)/(\d+)\] offset")
CHUNK_DONE_RE = re.compile(r"\[chunk (\d+)\] (\d+) frames in (\d+)s")


def run_streaming(cmd, log_file: Path, status: Status, attempt_label="", spf=None):
    """run_long をサブプロセス実行し stdout を log.txt に流しつつ進捗を status.json へ。"""
    total = status.d.get("frames_total")
    n_chunks = status.d.get("chunks")
    chunk_len = 77
    chunk_times = []
    t_chunk = None
    with open(log_file, "a") as lf:
        lf.write(f"\n===== {time.strftime('%F %T')} {attempt_label}: "
                 f"{' '.join(cmd)}\n")
        lf.flush()
        proc = subprocess.Popen(cmd, cwd=str(RUN_LONG.parent),
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:
            lf.write(line)
            lf.flush()
            m = PLAN_RE.search(line)
            if m:
                total, n_chunks, chunk_len = int(m[1]), int(m[2]), int(m[3])
                # ETA = フレーム数 × プリセット別の実測s/frame (stats.jsonでEMA学習)
                eta = int(total * spf) if spf else n_chunks * 330
                status.set(frames_total=total, chunks=n_chunks, eta_sec=eta)
                continue
            m = CHUNK_START_RE.search(line)
            if m:
                t_chunk = time.time()
                status.set(state="running", chunk=int(m[1]))
                continue
            m = CHUNK_DONE_RE.search(line)
            if m:
                i, secs = int(m[1]), int(m[3])
                chunk_times.append(secs if t_chunk is None
                                   else max(secs, time.time() - t_chunk))
                done = i + 1
                frames = chunk_len + (done - 1) * (chunk_len - CHUNK_OVERLAP)
                if total:
                    frames = min(frames, total)
                avg = sum(chunk_times) / len(chunk_times)
                remaining = (n_chunks - done) if n_chunks else 0
                status.set(chunk=i, frames_done=frames,
                           eta_sec=int(remaining * avg))
        proc.wait()
    return proc.returncode


def collect_outputs(run_tag, job_out: Path):
    src = OUT_ROOT / run_tag
    copied = []
    for name in RESULT_FILES:
        f = src / name
        if not f.exists():
            continue
        dst = job_out / name
        if dst.exists():
            dst.unlink()
        try:
            os.link(f, dst)          # 同一FSならハードリンク (コピー0秒)
        except OSError:
            shutil.copy2(f, dst)
        copied.append(name)
    return copied



STATS_PATH = Path(__file__).parent / "stats.json"
SPF_DEFAULT = {"hd": 26.0, "sd": 10.0}  # 実測初期値 (2026-07-12: HD=23-29s/fr)


def _stats_key(preset, args_dict):
    return f"{preset}" if preset else ("hd" if args_dict.get("hd") else "sd")


def spf_get(key, is_hd):
    try:
        st = json.loads(STATS_PATH.read_text())
        if key in st and st[key].get("spf"):
            return float(st[key]["spf"])
    except Exception:
        pass
    return SPF_DEFAULT["hd" if is_hd else "sd"]


def spf_update(key, spf_observed):
    try:
        st = json.loads(STATS_PATH.read_text()) if STATS_PATH.exists() else {}
    except Exception:
        st = {}
    old = st.get(key, {}).get("spf")
    new = spf_observed if old is None else 0.7 * float(old) + 0.3 * spf_observed
    st[key] = {"spf": round(new, 2), "n": st.get(key, {}).get("n", 0) + 1}
    try:
        STATS_PATH.write_text(json.dumps(st, indent=1))
    except Exception:
        pass


def process_job(job_dir: Path):
    job_name = sanitize(job_dir.name)
    job_out = OUTBOX / job_dir.name
    job_out.mkdir(parents=True, exist_ok=True)
    status = Status(job_out)
    log_file = job_out / "log.txt"

    def fail(msg):
        tail = ""
        if log_file.exists():
            tail = "\n".join(log_file.read_text().splitlines()[-50:])
        status.set(state="error", error=f"{msg}\n--- last log ---\n{tail}"[:20000])
        log(f"job {job_dir.name}: ERROR — {msg}")
        discord_notify(f"❌ vlog2anime bridge: **{job_dir.name}** failed — {msg}")

    try:
        job = json.loads((job_dir / "job.json").read_text())
    except Exception as e:
        return fail(f"job.json parse error: {e}")

    clip_name = job.get("clip", "clip.mov")
    clip_src = job_dir / clip_name
    if not clip_src.exists():
        return fail(f"clip not found: {clip_name}")

    # run_long は同名既存ファイルを上書きコピーしない → 一意名で自前コピー
    clip_dst = COMFY_INPUT / f"bridge_{job_name}_{sanitize(clip_name)}"
    try:
        if (not clip_dst.exists()
                or clip_dst.stat().st_size != clip_src.stat().st_size):
            shutil.copy2(clip_src, clip_dst)
        cmd, orientation, preset_name = build_cmd(job_name, job, clip_dst)
    except Exception as e:
        return fail(str(e))

    if not ensure_comfy():
        return fail("ComfyUI did not come up within 3 min")

    run_tag = f"bridge_{job_name}"
    state_json = OUT_ROOT / run_tag / "state.json"
    if state_json.exists() and "--resume" not in cmd:
        cmd.append("--resume")       # watcher 再起動で中断されたジョブの続きから

    status.set(state="running", started=time.time(), error=None)
    log(f"job {job_dir.name}: start preset={preset_name} "
        f"orientation={orientation}\n  cmd: {' '.join(cmd)}")

    spf = spf_get(preset_name, "--hd" in cmd)
    rc = run_streaming(cmd, log_file, status, "attempt 1", spf=spf)
    if rc != 0:
        log(f"job {job_dir.name}: rc={rc}, retrying once with --resume")
        retry = cmd + ([] if "--resume" in cmd else ["--resume"])
        if not ensure_comfy():
            return fail("ComfyUI down before retry")
        rc = run_streaming(retry, log_file, status, "attempt 2 (--resume)", spf=spf)
    if rc != 0:
        return fail(f"run_long exited rc={rc} (after retry)")

    copied = collect_outputs(run_tag, job_out)
    if not copied:
        return fail("run_long succeeded but no output files found")
    # 実測 s/frame を学習 (次回ETAに反映)
    try:
        dur = time.time() - (status.d.get("started") or time.time())
        ft = status.d.get("frames_total") or 0
        if ft > 0 and dur > 0:
            spf_update(preset_name, dur / ft)
    except Exception:
        pass
    status.set(state="done", error=None,
               eta_sec=0, frames_done=status.d.get("frames_total")
               or status.d.get("frames_done"))
    (job_out / "done.flag").write_text(time.strftime("%F %T\n"))  # AE はこれを待つ
    mins = (time.time() - status.d["started"]) / 60
    log(f"job {job_dir.name}: DONE ({', '.join(copied)}) in {mins:.1f} min")
    discord_notify(
        f"✅ vlog2anime bridge: **{job_dir.name}** done "
        f"({status.d.get('frames_total') or '?'}fr, {mins:.0f}min, "
        f"preset {preset_name}) → outbox/{job_dir.name}/")


def job_ready(job_dir: Path):
    jj = job_dir / "job.json"
    if not jj.exists():
        return False
    if (job_dir / "submit.flag").exists():   # 推奨: AE パネルは最後にこれを書く
        return True
    return time.time() - jj.stat().st_mtime > STABLE_SEC  # フォールバック


def job_state(job_dir: Path):
    sp = OUTBOX / job_dir.name / "status.json"
    if not sp.exists():
        return None
    try:
        return json.loads(sp.read_text()).get("state")
    except Exception:
        return None


def scan_ready():
    """ready かつ未完了のジョブを提出順 (submit.flag / job.json の mtime) で返す。"""
    jobs = []
    for d in INBOX.iterdir():
        if not d.is_dir() or not job_ready(d):
            continue
        if job_state(d) in ("done", "error"):
            continue
        flag = d / "submit.flag"
        mt = (flag if flag.exists() else d / "job.json").stat().st_mtime
        jobs.append((mt, d))
    return [d for _, d in sorted(jobs)]


def marker_thread():
    """メインがジョブ実行中でも、新着ジョブに即 queued ステータスを付ける。"""
    while True:
        try:
            for d in scan_ready():
                out = OUTBOX / d.name
                if not (out / "status.json").exists():
                    out.mkdir(parents=True, exist_ok=True)
                    Status(out).set(state="queued")
                    log(f"job {d.name}: queued")
        except Exception as e:
            log(f"marker error (ignored): {e}")
        time.sleep(POLL)


def main():
    INBOX.mkdir(parents=True, exist_ok=True)
    OUTBOX.mkdir(parents=True, exist_ok=True)
    log(f"bridge watcher up — inbox={INBOX} outbox={OUTBOX} poll={POLL}s")
    # watcher 再起動時: running のまま取り残されたジョブは queued に戻す
    for sp in OUTBOX.glob("*/status.json"):
        try:
            d = json.loads(sp.read_text())
            if d.get("state") == "running":
                d["state"] = "queued"
                write_json_atomic(sp, d)
                log(f"job {sp.parent.name}: stale 'running' → requeued")
        except Exception:
            pass
    threading.Thread(target=marker_thread, daemon=True).start()
    while True:
        ready = scan_ready()
        if ready:
            job = ready[0]                       # FIFO・直列 (GPU 1本)
            out = OUTBOX / job.name
            out.mkdir(parents=True, exist_ok=True)
            try:
                process_job(job)
            except Exception as e:
                log(f"job {job.name}: unhandled {e!r}")
                try:
                    Status(out).set(state="error", error=f"watcher exception: {e!r}")
                except Exception:
                    pass
        time.sleep(POLL)


if __name__ == "__main__":
    main()
