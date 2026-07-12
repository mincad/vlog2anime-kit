#!/usr/bin/env python3
"""ui2api.py — ComfyUI の UI ワークフロー JSON (litegraph) を API 形式に変換して実行する。

- bypass(mode=4) はパススルー解決（同型の入力へ接続を付け替え）
- widgets_values は /object_info の入力定義順でマッピング
  (seed 直後の 'fixed' 等 control_after_generate は自動スキップ)
- 値が足りないウィジェットは object_info のデフォルトで補完

使い方:
  python3 ui2api.py <workflow.json>                 # 変換して実行、完了まで待つ
  python3 ui2api.py <workflow.json> --dry           # API JSON を出力するだけ
  python3 ui2api.py <workflow.json> --enable 23     # bypassノードを有効化して実行
  python3 ui2api.py <workflow.json> --set 13.frame_load_cap=33 --set 19.seed=7
"""
import argparse
import copy
import json
import sys
import time
import urllib.request

SKIP_TYPES = {"Note", "MarkdownNote", "SetNode", "GetNode", "PreviewImage"}
CONTROL_VALUES = {"fixed", "increment", "decrement", "randomize"}


def http_json(url, payload=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def is_widget_input(spec):
    t = spec[0]
    if isinstance(t, list) or t == "COMBO":
        return True  # COMBO (旧: 選択肢list / 新: "COMBO"+options)
    if t in ("INT", "FLOAT", "STRING", "BOOLEAN"):
        opts = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
        return not opts.get("forceInput")
    return False


def ordered_inputs(objinfo_entry):
    """object_info の required→optional 順で (name, spec, required) を返す"""
    out = []
    inp = objinfo_entry.get("input", {})
    for section, req in (("required", True), ("optional", False)):
        for name, spec in inp.get(section, {}).items():
            out.append((name, spec, req))
    return out


def convert(graph, object_info, enable=(), disable=()):
    nodes = {n["id"]: copy.deepcopy(n) for n in graph["nodes"]}
    for nid in enable:
        nodes[nid]["mode"] = 0
    for nid in disable:
        nodes[nid]["mode"] = 4
    links = {l[0]: l for l in graph["links"]}  # id -> [id, src, src_slot, dst, dst_slot, type]

    # KJNodes SetNode/GetNode: 変数名 -> SetNodeの入力リンク
    setnode_link = {}
    for n in nodes.values():
        if n["type"] == "SetNode" and n.get("inputs"):
            name = (n.get("widgets_values") or [""])[0]
            setnode_link[name] = n["inputs"][0].get("link")

    def resolve_source(link_id):
        """bypass/SetNode/GetNodeを辿って実効ソース (node_id, slot) を返す。無ければ None"""
        if link_id is None or link_id not in links:
            return None
        _, src, src_slot, _, _, ltype = links[link_id]
        n = nodes.get(src)
        if n is None:
            return None
        if n["type"] == "SetNode":  # パススルー
            return resolve_source(n["inputs"][0].get("link"))
        if n["type"] == "GetNode":  # 変数参照 → 対応するSetNodeの入力へ
            name = (n.get("widgets_values") or [""])[0]
            return resolve_source(setnode_link.get(name))
        if n["mode"] in (2, 4):  # muted / bypassed → 同型入力へパススルー
            for inp in n.get("inputs", []):
                if inp.get("type") == ltype and inp.get("link") is not None:
                    return resolve_source(inp["link"])
            return None
        return (src, src_slot)

    prompt = {}
    for nid, n in nodes.items():
        if n["mode"] in (2, 4) or n["type"] in SKIP_TYPES:
            continue
        info = object_info.get(n["type"])
        if info is None:
            raise RuntimeError(f"node {nid}: unknown class_type {n['type']} (server missing custom node?)")
        linked = {}  # input name -> link id
        for inp in n.get("inputs", []):
            if inp.get("link") is not None:
                linked[inp["name"]] = inp["link"]
        api_inputs = {}
        raw_wv = n.get("widgets_values")
        wv_dict = raw_wv if isinstance(raw_wv, dict) else None  # VHS系の新dict形式
        wv = [] if wv_dict is not None else list(raw_wv or [])
        wi = 0
        for name, spec, required in ordered_inputs(info):
            is_w = is_widget_input(spec)
            wval, has_wval = None, False
            if is_w:
                # ウィジェット値の取り出し。リンク接続済みでも widgets_values に
                # 値は残る(新フロントエンド形式)ため、必ず1枠消費してズレを防ぐ
                if wv_dict is not None:
                    if name in wv_dict:
                        wval, has_wval = wv_dict[name], True
                elif wi < len(wv):
                    wval, has_wval = wv[wi], True
                    wi += 1
                    # seed/noise_seed 直後の control_after_generate 値をスキップ
                    if name in ("seed", "noise_seed") and wi < len(wv) \
                            and isinstance(wv[wi], str) and wv[wi] in CONTROL_VALUES:
                        wi += 1
            if name in linked:
                src = resolve_source(linked[name])
                if src is not None:
                    api_inputs[name] = [str(src[0]), src[1]]
                    continue
                # リンク先が bypass で行き止まり → ウィジェット/デフォルトへ
            if is_w:
                if has_wval:
                    api_inputs[name] = wval
                else:
                    opts = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
                    if "default" in opts:
                        api_inputs[name] = opts["default"]
                    elif isinstance(spec[0], list) and spec[0]:
                        api_inputs[name] = spec[0][0]
                    elif spec[0] == "COMBO" and opts.get("options"):
                        api_inputs[name] = opts["options"][0]
                    elif required:
                        raise RuntimeError(f"node {nid} {n['type']}: missing widget value for '{name}'")
            elif name in linked:
                pass  # 接続必須だが bypass で消えた
            elif required:
                raise RuntimeError(f"node {nid} {n['type']}: required input '{name}' not connected")
        prompt[str(nid)] = {"class_type": n["type"], "inputs": api_inputs}

    # どの出力ノードからも到達できない孤児ノードを間引く（bypassで出力が消えた枝）
    referenced = set()
    outputs = [k for k, v in prompt.items()
               if object_info[v["class_type"]].get("output_node")]
    stack = list(outputs)
    while stack:
        k = stack.pop()
        if k in referenced:
            continue
        referenced.add(k)
        for val in prompt[k]["inputs"].values():
            if isinstance(val, list) and len(val) == 2 and str(val[0]) in prompt:
                stack.append(str(val[0]))
    return {k: v for k, v in prompt.items() if k in referenced}


def apply_sets(prompt, sets):
    for s in sets:
        addr, _, raw = s.partition("=")
        nid, _, name = addr.partition(".")
        if nid not in prompt:
            raise SystemExit(f"--set: node {nid} not in prompt (bypassed?)")
        try:
            val = json.loads(raw)
        except json.JSONDecodeError:
            val = raw
        prompt[nid]["inputs"][name] = val
    return prompt


def run(server, prompt, wait=True, poll=5.0):
    res = http_json(f"{server}/prompt", {"prompt": prompt})
    if "error" in res:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        raise SystemExit("prompt rejected")
    pid = res["prompt_id"]
    print(f"prompt_id={pid}")
    if not wait:
        return pid, None
    t0 = time.time()
    while True:
        time.sleep(poll)
        hist = http_json(f"{server}/history/{pid}", timeout=30)
        if pid in hist:
            entry = hist[pid]
            status = entry.get("status", {})
            print(f"done in {time.time()-t0:.0f}s status={status.get('status_str')}")
            if status.get("status_str") == "error":
                for m in status.get("messages", []):
                    if m[0] == "execution_error":
                        print(json.dumps(m[1], indent=2, ensure_ascii=False)[:3000])
                raise SystemExit(1)
            for nid, out in entry.get("outputs", {}).items():
                for key in ("images", "gifs", "video"):
                    for item in out.get(key, []) or []:
                        if isinstance(item, dict) and "filename" in item:
                            print(f"  node {nid}: {item.get('subfolder','')}/{item['filename']}")
            return pid, entry
        print(f"  running... {time.time()-t0:.0f}s", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workflow")
    ap.add_argument("--server", default="http://127.0.0.1:8188")
    ap.add_argument("--enable", type=int, action="append", default=[], help="このIDのbypassを解除")
    ap.add_argument("--disable", type=int, action="append", default=[], help="このIDをbypass扱いに")
    ap.add_argument("--set", action="append", default=[], help="NODE.input=value (JSON可)")
    ap.add_argument("--dry", action="store_true", help="API JSONを出力するだけ")
    ap.add_argument("--no-wait", action="store_true")
    args = ap.parse_args()

    graph = json.load(open(args.workflow))
    object_info = http_json(f"{args.server}/object_info", timeout=60)
    prompt = convert(graph, object_info, enable=args.enable, disable=args.disable)
    prompt = apply_sets(prompt, args.set)
    if args.dry:
        json.dump(prompt, sys.stdout, indent=2, ensure_ascii=False)
        print()
        return
    run(args.server, prompt, wait=not args.no_wait)


if __name__ == "__main__":
    main()
