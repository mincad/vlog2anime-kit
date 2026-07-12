// DGXBridge.jsx
// MVKit — DGX Linux 機との共有フォルダ経由で、カットしたクリップをAIアニメ変換(vlog2anime)に往復させるブリッジパネル
// 対象: After Effects 2026 / Windows / 日本語UI  【実機未検証 — LIMITATIONS.md 参照】
// 使い方:
//   1. 「ブリッジフォルダ」に共有フォルダ(例 \\DGX\vlog2anime または Z:\vlog2anime)を設定
//   2. プリセット/向き/最大フレーム/追加プロンプトを設定
//   3. 「ワークエリアを送信」or「選択レイヤーを送信」→ レンダリング後 inbox/<jobid>/ に投函
//   4. パネルが5秒ごとに outbox/<jobid>/status.json をポーリング、done.flag で自動読み込み
//      (fg はソースコンポの最前面レイヤーとして配置、bg/matte/raw は「DGX/<jobid>」ビンへ)
(function (thisObj) {
    var SCRIPT_NAME = "DGXBridge";
    var VERSION = "1.0.10";
    var SETSEC = "MVKit_DGXBridge";

    var POLL_MS = 15000;  // UNC読みはUIスレッドを塞ぐ。変換中のAE作業を軽くするため15s
    var FILE_CLIP_BASE = "clip";          // 拡張子はテンプレートに応じて .avi / .mov
    var FILE_JOB = "job.json";
    var FILE_SUBMIT = "submit.flag";      // 【契約】これを最後に書く=投函完了の合図
    var FILE_STATUS = "status.json";
    var FILE_DONE = "done.flag";
    var FILE_ERROR = "error.flag";
    var RESULT_FILES = ["fg_prores4444.mov", "bg_prores4444.mov", "matte.mp4", "raw.mp4"];
    var RESULT_FG_INDEX = 0;              // レイヤー配置: fg=最前面
    var RESULT_BG_INDEX = 1;              // レイヤー配置: bg=fgの直下

    var DEFAULT_PRESET = "default";

    // ジョブ状態
    var ST_SENT = "sent";                 // 投函済み・処理待ち/処理中
    var ST_DONE_NOIMPORT = "done_pending"; // done.flag 検出・取り込み未完(失敗含む)
    var ST_IMPORTED = "imported";         // 取り込み完了(終端)
    var ST_FAILED = "failed";             // DGX側エラー(終端)

    // ==================== 汎用 ====================
    function getActiveComp() {
        var item = app.project.activeItem;
        return (item && item instanceof CompItem) ? item : null;
    }

    function parseIntSafe(text, def) {
        var n = parseInt(text, 10);
        return isNaN(n) ? def : n;
    }

    function pad2(n) {
        return (n < 10 ? "0" : "") + n;
    }

    function nowStamp() {
        var d = new Date();
        return "" + d.getFullYear() + pad2(d.getMonth() + 1) + pad2(d.getDate()) +
            "_" + pad2(d.getHours()) + pad2(d.getMinutes()) + pad2(d.getSeconds());
    }

    // コンポ名 → ジョブID用スラッグ(ASCII英数と _ のみ、最大20文字。日本語名は落ちるので空なら "comp")
    function slugify(name) {
        var out = "";
        var i, c;
        for (i = 0; i < name.length; i++) {
            if (out.length >= 20) { break; }
            c = name.charAt(i);
            if ((c >= "a" && c <= "z") || (c >= "0" && c <= "9")) {
                out += c;
            } else if (c >= "A" && c <= "Z") {
                out += c.toLowerCase();
            } else if (c === "-" || c === "_" || c === " ") {
                if (out.length > 0 && out.charAt(out.length - 1) !== "_") { out += "_"; }
            }
        }
        // 末尾の _ を除去
        while (out.length > 0 && out.charAt(out.length - 1) === "_") {
            out = out.substring(0, out.length - 1);
        }
        return (out === "") ? "comp" : out;
    }

    function hex4(n) {
        var h = n.toString(16);
        while (h.length < 4) { h = "0" + h; }
        return h;
    }

    // ==================== JSON (自前・ES3) ====================
    // ExtendScript に JSON オブジェクトは無い(規約でグローバル追加も禁止)。
    // 読み: eval は使わず再帰下降パーサ(部分書き込み中のファイルでも安全に例外で落ちるだけ)。
    // 書き: 必要なのは job.json のフラット構造のみなので文字列組み立て。

    function djParse(text) {
        var pos = 0;
        var len = text.length;

        function ws() {
            var c;
            while (pos < len) {
                c = text.charAt(pos);
                if (c === " " || c === "\t" || c === "\n" || c === "\r") { pos++; } else { break; }
            }
        }
        function fail(msg) {
            throw new Error("JSON parse: " + msg + " (pos " + pos + ")");
        }
        function lit(word, val) {
            if (text.substr(pos, word.length) !== word) { fail("literal " + word); }
            pos += word.length;
            return val;
        }
        function num() {
            var s = pos;
            var c = text.charAt(pos);
            if (c === "-") { pos++; }
            while (pos < len) {
                c = text.charAt(pos);
                if ((c >= "0" && c <= "9") || c === "." || c === "e" || c === "E" || c === "+" || c === "-") {
                    pos++;
                } else {
                    break;
                }
            }
            var n = parseFloat(text.substring(s, pos));
            if (isNaN(n)) { fail("number"); }
            return n;
        }
        function str() {
            pos++; // opening quote
            var out = "";
            var c, e;
            while (pos < len) {
                c = text.charAt(pos);
                if (c === "\"") { pos++; return out; }
                if (c === "\\") {
                    pos++;
                    e = text.charAt(pos);
                    if (e === "u") {
                        out += String.fromCharCode(parseInt(text.substr(pos + 1, 4), 16));
                        pos += 5;
                    } else {
                        if (e === "n") { out += "\n"; }
                        else if (e === "t") { out += "\t"; }
                        else if (e === "r") { out += "\r"; }
                        else if (e === "b") { out += "\b"; }
                        else if (e === "f") { out += "\f"; }
                        else { out += e; } // \" \\ \/ その他
                        pos++;
                    }
                } else {
                    out += c;
                    pos++;
                }
            }
            fail("unterminated string");
            return "";
        }
        function arr() {
            pos++; // [
            var a = [];
            ws();
            if (text.charAt(pos) === "]") { pos++; return a; }
            while (pos < len) {
                a[a.length] = value();
                ws();
                var c = text.charAt(pos);
                if (c === ",") { pos++; continue; }
                if (c === "]") { pos++; return a; }
                fail("array");
            }
            fail("unterminated array");
            return a;
        }
        function obj() {
            pos++; // {
            var o = {};
            ws();
            if (text.charAt(pos) === "}") { pos++; return o; }
            while (pos < len) {
                ws();
                if (text.charAt(pos) !== "\"") { fail("object key"); }
                var k = str();
                ws();
                if (text.charAt(pos) !== ":") { fail("colon"); }
                pos++;
                o[k] = value();
                ws();
                var c = text.charAt(pos);
                if (c === ",") { pos++; continue; }
                if (c === "}") { pos++; return o; }
                fail("object");
            }
            fail("unterminated object");
            return o;
        }
        function value() {
            ws();
            if (pos >= len) { fail("empty"); }
            var c = text.charAt(pos);
            if (c === "{") { return obj(); }
            if (c === "[") { return arr(); }
            if (c === "\"") { return str(); }
            if (c === "t") { return lit("true", true); }
            if (c === "f") { return lit("false", false); }
            if (c === "n") { return lit("null", null); }
            return num();
        }

        var v = value();
        ws();
        // 末尾ゴミは許容しない(部分書き込み検出のため)
        if (pos < len) { fail("trailing garbage"); }
        return v;
    }

    function djQuote(s) {
        if (s === null || s === undefined) { s = ""; }
        s = String(s);
        var out = "\"";
        var i, c, code;
        for (i = 0; i < s.length; i++) {
            c = s.charAt(i);
            code = s.charCodeAt(i);
            if (c === "\"") { out += "\\\""; }
            else if (c === "\\") { out += "\\\\"; }
            else if (c === "\n") { out += "\\n"; }
            else if (c === "\r") { out += "\\r"; }
            else if (c === "\t") { out += "\\t"; }
            else if (code < 32) { out += "\\u" + hex4(code); }
            else { out += c; } // 非ASCIIはUTF-8エンコードのままでOK
        }
        return out + "\"";
    }

    // ==================== ファイルI/O ====================
    // パスは常に "/" 区切りへ正規化。UNC は \\DGX\share → //DGX/share (File/Folderが解釈する)
    function normPath(p) {
        // 【実機知見 2026-07-12】UNCを "//server/…" のスラッシュ形式へ変換すると
        // ExtendScriptのURI解釈でAEレンダーキューに "||server\…" と化けて渡り
        // 「ディレクトリが存在しません」になる。Windowsネイティブの
        // バックスラッシュ形式のまま扱う (File/Folderは fsName 形式を受ける)
        p = String(p).replace(/\//g, "\\");
        // 末尾セパレータ除去(UNCルート "\\\\" は保護)
        while (p.length > 2 && p.charAt(p.length - 1) === "\\") {
            p = p.substring(0, p.length - 1);
        }
        return p;
    }

    // パス連結もバックスラッシュで統一 (混在はAE出力モジュールで事故る)
    function joinPath(base, name) {
        return base + "\\" + name;
    }

    // 【実機知見 2026-07-12 v1.0.6】UNCへの File.copy は失敗するだけでなく
    //  「成功しても激遅い」問題があった (実測 3MB/s、Gigabit LAN の 1/15)。
    //  一方 `cmd /c copy` は CopyFileW を叩くので UNC でも実測 ~47MB/s 出る。
    //  → OSコピーを最優先に。File.copy は AE のファイルロック解放を待つ間の
    //  リトライ手段としてのみ有用。バイナリは最終手段。
    // 1) OSコピー (cmd /c copy — Windows ネイティブ CopyFileW。速い&UNC安定)
    // 2) File.copy をリトライ (ロック解放待ち 0.5s×6。cmd 失敗時のフォールバック)
    // 3) バイナリ手動コピー (最終手段。大きいファイルは激遅)
    function copyFileRobust(srcPath, dstPath) {
        try {
            system.callSystem('cmd.exe /c copy /Y "' + srcPath + '" "' + dstPath + '"');
            if ((new File(dstPath)).exists) { return "oscopy"; }
        } catch (eS) {}
        var i;
        for (i = 0; i < 6; i++) {
            try {
                if ((new File(srcPath)).copy(dstPath)) { return "copy"; }
            } catch (eC) {}
            $.sleep(500);
        }
        try {
            var src = new File(srcPath);
            var dst = new File(dstPath);
            src.encoding = "BINARY";
            dst.encoding = "BINARY";
            if (src.open("r")) {
                if (dst.open("w")) {
                    while (!src.eof) { dst.write(src.read(1048576)); }
                    dst.close();
                    src.close();
                    if ((new File(dstPath)).exists) { return "binary"; }
                } else {
                    src.close();
                }
            }
        } catch (eB) {}
        return null;
    }

    function readTextFile(f) {
        var txt = null;
        try {
            f.encoding = "UTF-8";
            if (f.open("r")) {
                txt = f.read();
                f.close();
            }
        } catch (eRead) {
            try { f.close(); } catch (eClose) {}
            txt = null;
        }
        if (txt !== null && txt.length > 0 && txt.charCodeAt(0) === 0xFEFF) {
            txt = txt.substring(1); // BOM除去
        }
        return txt;
    }

    function writeTextFile(f, s) {
        try {
            f.encoding = "UTF-8";
            f.lineFeed = "Unix";
            if (!f.open("w")) { return false; }
            f.write(s);
            f.close();
            return f.exists;
        } catch (eWrite) {
            try { f.close(); } catch (eClose) {}
            return false;
        }
    }

    // JSONファイルを読む。存在しない/読めない/壊れている(=書き込み途中含む)場合は null
    function readJsonFile(path) {
        var f = new File(path);
        if (!f.exists) { return null; }
        var txt = readTextFile(f);
        if (txt === null || txt === "") { return null; }
        try {
            return djParse(txt);
        } catch (eParse) {
            return null; // 部分書き込みは次のポーリングで再試行
        }
    }

    // ==================== 設定・状態 ====================
    var gPrefs = {
        bridgePath: "",
        preset: DEFAULT_PRESET,
        orientIndex: 0,   // 0=auto 1=portrait 2=landscape
        maxFrames: 0,
        promptExtra: ""
    };
    var ORIENT_VALUES = ["auto", "portrait", "landscape"];
    var ORIENT_LABELS = ["自動", "縦 (portrait)", "横 (landscape)"];

    // ジョブレコード: { id, state, compId, compName, spanStart, statusText }
    var gJobs = [];

    function getSet(key, def) {
        try {
            if (app.settings.haveSetting(SETSEC, key)) {
                return app.settings.getSetting(SETSEC, key);
            }
        } catch (eGet) {}
        return def;
    }

    function putSet(key, val) {
        try {
            app.settings.saveSetting(SETSEC, key, String(val));
        } catch (ePut) {}
    }

    function loadPrefs() {
        gPrefs.bridgePath = getSet("bridgePath", "");
        gPrefs.preset = getSet("preset", DEFAULT_PRESET);
        gPrefs.orientIndex = parseIntSafe(getSet("orientIndex", "0"), 0);
        if (gPrefs.orientIndex < 0 || gPrefs.orientIndex > 2) { gPrefs.orientIndex = 0; }
        gPrefs.maxFrames = parseIntSafe(getSet("maxFrames", "0"), 0);
        gPrefs.promptExtra = getSet("promptExtra", "");
    }

    function savePrefs() {
        putSet("bridgePath", gPrefs.bridgePath);
        putSet("preset", gPrefs.preset);
        putSet("orientIndex", gPrefs.orientIndex);
        putSet("maxFrames", gPrefs.maxFrames);
        putSet("promptExtra", gPrefs.promptExtra);
    }

    // ジョブ永続化: フィールドは "|" 区切り(コンポ名は表示用なので "|" ";" を潰して保存)
    function sanitizeForStore(s) {
        return String(s).replace(/[|;\n\r]/g, "_");
    }

    function saveJobs() {
        var recs = [];
        var i, j;
        for (i = 0; i < gJobs.length; i++) {
            j = gJobs[i];
            recs[recs.length] = [j.id, j.state, j.compId, j.spanStart, sanitizeForStore(j.compName)].join("|");
        }
        putSet("jobs", recs.join(";"));
    }

    function loadJobs() {
        gJobs = [];
        var raw = getSet("jobs", "");
        if (raw === "") { return; }
        var recs = raw.split(";");
        var i, p;
        for (i = 0; i < recs.length; i++) {
            if (recs[i] === "") { continue; }
            p = recs[i].split("|");
            if (p.length < 5) { continue; }
            gJobs[gJobs.length] = {
                id: p[0],
                state: p[1],
                compId: parseIntSafe(p[2], -1),
                spanStart: parseFloat(p[3]) || 0,
                compName: p[4],
                statusText: ""
            };
        }
    }

    function findJob(id) {
        var i;
        for (i = 0; i < gJobs.length; i++) {
            if (gJobs[i].id === id) { return gJobs[i]; }
        }
        return null;
    }

    // ==================== ブリッジフォルダ ====================
    function bridgeRoot() {
        var p = normPath(gPrefs.bridgePath);
        return (p === "") ? null : p;
    }

    function bridgeOk() {
        var p = bridgeRoot();
        if (p === null) { return false; }
        try {
            return (new Folder(p)).exists;
        } catch (eBr) {
            return false;
        }
    }

    function inboxJobDir(jobId) { return joinPath(joinPath(bridgeRoot(), "inbox"), jobId); }
    function outboxJobDir(jobId) { return joinPath(joinPath(bridgeRoot(), "outbox"), jobId); }

    function ensureFolder(path) {
        var f = new Folder(path);
        if (!f.exists) {
            if (!f.create()) { return null; }
        }
        return f;
    }

    // presets.json のキー一覧(読めなければ null)
    function loadPresetNames() {
        if (!bridgeOk()) { return null; }
        var obj = readJsonFile(joinPath(bridgeRoot(), "presets.json"));
        if (obj === null || typeof obj !== "object") { return null; }
        var names = [];
        var k;
        for (k in obj) {
            if (obj.hasOwnProperty(k)) { names[names.length] = k; }
        }
        return (names.length > 0) ? names : null;
    }

    // ==================== レンダリング ====================
    // 出力モジュールテンプレート選択。優先順:
    //   1. "DGXBridge" (ユーザー定義。QuickTime系を想定 → clip.mov)
    //   2. "Lossless" / "ロスレス圧縮" / lossless系 (AE標準。Windows=AVI → clip.avi)
    //   3. 既定のまま (→ clip.avi と命名するが実体は既定の形式)
    // ※ 実際にできたファイル名を走査して job.json の "clip" に記録するので、
    //    拡張子がズレても DGX 側は job.json の clip を読めば正しく扱える。
    function pickOutputTemplate(om) {
        var names = [];
        try { names = om.templates; } catch (eT) { names = []; }
        var i, w, low;
        var exact = ["DGXBridge", "Lossless", "ロスレス圧縮"];
        var exts = [".mov", ".avi", ".avi"];
        for (w = 0; w < exact.length; w++) {
            for (i = 0; i < names.length; i++) {
                if (names[i] === exact[w]) {
                    return { name: names[i], ext: exts[w] };
                }
            }
        }
        for (i = 0; i < names.length; i++) {
            if (names[i].substring(0, 7) === "_HIDDEN") { continue; }
            low = names[i].toLowerCase();
            if (low.indexOf("lossless") >= 0 || names[i].indexOf("ロスレス") >= 0) {
                return { name: names[i], ext: ".avi" };
            }
        }
        return { name: null, ext: ".avi" };
    }

    // comp の [spanStart, spanStart+spanDur] をレンダリングして destDir/clip.<ext> に出力。
    // 成功時は実ファイル名(例 "clip.avi")、失敗時は null。
    // 既存のキュー項目は一時的に render=false にして退避、終了後に復元する。
    function renderClip(comp, spanStart, spanDur, destDir) {
        var rq = app.project.renderQueue;
        var paused = [];
        var rqi = null;
        var i;

        // 既にキューにある項目を退避(勝手に一緒にレンダリングされる事故を防ぐ)
        for (i = 1; i <= rq.numItems; i++) {
            try {
                if (rq.item(i).status === RQItemStatus.QUEUED) {
                    paused[paused.length] = rq.item(i);
                    rq.item(i).render = false;
                }
            } catch (ePause) {}
        }

        var resultName = null;
        try {
            rqi = rq.items.add(comp);
            rqi.timeSpanStart = spanStart;
            rqi.timeSpanDuration = spanDur;

            var om = rqi.outputModule(1);
            var tpl = pickOutputTemplate(om);
            if (tpl.name !== null) {
                try {
                    om.applyTemplate(tpl.name);
                } catch (eTpl) {
                    tpl.ext = ".avi"; // テンプレ適用失敗 → 既定モジュールのまま
                }
            }
            var clipName = FILE_CLIP_BASE + tpl.ext;
            om.file = new File(joinPath(destDir, clipName));

            rq.render(); // 同期・ブロッキング

            if (rqi.status !== RQItemStatus.DONE) {
                return null;
            }
            // AEが拡張子や連番を変える場合に備えて実ファイルを走査
            var made = (new Folder(destDir)).getFiles(FILE_CLIP_BASE + "*");
            if (made !== null && made.length > 0 && made[0] instanceof File) {
                resultName = String(made[0].name);
            } else {
                resultName = null;
            }
            return resultName;
        } finally {
            try { if (rqi !== null) { rqi.remove(); } } catch (eRm) {}
            for (i = 0; i < paused.length; i++) {
                try { paused[i].render = true; } catch (eRestore) {}
            }
        }
    }

    // ==================== 送信 ====================
    function buildJobJson(o) {
        var s = "{\n";
        s += "  \"preset\": " + djQuote(o.preset) + ",\n";
        s += "  \"clip\": " + djQuote(o.clip) + ",\n";
        s += "  \"orientation\": " + djQuote(o.orientation) + ",\n";
        s += "  \"fps\": 16,\n";
        s += "  \"max_frames\": " + o.maxFrames + ",\n";
        s += "  \"prompt_extra\": " + djQuote(o.promptExtra) + "\n";
        s += "}\n";
        return s;
    }

    // 共通送信処理。renderFn(destDir) はクリップを destDir に書き、実ファイル名 or null を返す。
    // spanStart は結果 fg レイヤーを合わせるコンポ内時刻。
    function submitJob(comp, spanStart, renderFn, ui) {
        if (!bridgeOk()) {
            alert(SCRIPT_NAME + ": ブリッジフォルダが見つかりません。\n" + gPrefs.bridgePath);
            return;
        }
        if (ensureFolder(joinPath(bridgeRoot(), "inbox")) === null) {
            alert(SCRIPT_NAME + ": inbox フォルダを作成できません(書き込み権限を確認)。");
            return;
        }

        var jobId = "ae_" + nowStamp() + "_" + slugify(comp.name);
        if (findJob(jobId) !== null) {
            jobId += "b"; // 同秒二連打の衝突回避
        }
        var dir = inboxJobDir(jobId);
        if (ensureFolder(dir) === null) {
            alert(SCRIPT_NAME + ": ジョブフォルダを作成できません。\n" + dir);
            return;
        }

        // 1) レンダリング(ブロッキング。AEのレンダリング進捗ダイアログが出る)
        // 【実機知見 2026-07-12】AEレンダーキューのUNC直接出力は不安定
        // (「||server\...は存在しません」エラー)。ローカルtempへ出力してから
        // File.copy で共有へ転送する (ExtendScriptのファイルI/OはUNCで安定)
        var localDir = joinPath(Folder.temp.fsName, "DGXBridge_" + jobId);
        if (ensureFolder(localDir) === null) {
            alert(SCRIPT_NAME + ": 一時フォルダを作成できません。\n" + localDir);
            return;
        }
        ui.setStatus("レンダリング中... " + jobId);
        var clipName = null;
        try {
            clipName = renderFn(localDir);
        } catch (eRender) {
            alert(SCRIPT_NAME + ": レンダリング失敗\n" + eRender.toString());
            clipName = null;
        }
        if (clipName === null) {
            ui.setStatus("レンダリング失敗: " + jobId);
            return;
        }
        // ローカル→共有へ転送 (リトライ+OSコピー+バイナリの三段構え)
        ui.setStatus("転送中... " + jobId);
        var copyHow = copyFileRobust(joinPath(localDir, clipName), joinPath(dir, clipName));
        if (copyHow === null) {
            var srcDiag = new File(joinPath(localDir, clipName));
            alert(SCRIPT_NAME + ": クリップを共有フォルダへ転送できません。\n" +
                  "src: " + srcDiag.fsName + " (exists=" + srcDiag.exists +
                  (srcDiag.exists ? ", " + Math.round(srcDiag.length / 1048576) + "MB" : "") + ")\n" +
                  "dst: " + joinPath(dir, clipName));
            ui.setStatus("転送失敗: " + jobId);
            return;
        }
        try { // 一時ファイル掃除 (失敗しても無害)
            (new File(joinPath(localDir, clipName))).remove();
            (new Folder(localDir)).remove();
        } catch (eClean) {}

        // 2) job.json
        var jobObj = {
            preset: gPrefs.preset,
            clip: clipName,
            orientation: ORIENT_VALUES[gPrefs.orientIndex],
            maxFrames: gPrefs.maxFrames,
            promptExtra: gPrefs.promptExtra
        };
        if (!writeTextFile(new File(joinPath(dir, FILE_JOB)), buildJobJson(jobObj))) {
            alert(SCRIPT_NAME + ": job.json の書き込みに失敗しました。");
            ui.setStatus("job.json 書き込み失敗: " + jobId);
            return;
        }

        // 3) submit.flag は必ず最後(DGX側watcherの準備完了シグナル)
        if (!writeTextFile(new File(joinPath(dir, FILE_SUBMIT)), "")) {
            alert(SCRIPT_NAME + ": submit.flag の書き込みに失敗しました。");
            ui.setStatus("submit.flag 書き込み失敗: " + jobId);
            return;
        }

        gJobs[gJobs.length] = {
            id: jobId,
            state: ST_SENT,
            compId: comp.id,
            compName: comp.name,
            spanStart: spanStart,
            statusText: "投函済み"
        };
        saveJobs();
        ui.refreshJobList();
        ui.setStatus("投函完了: " + jobId);
    }

    // 【実機知見 2026-07-12 v1.0.5】max_frames はDGX側の変換上限だが、AEレンダー側で
    // 尺を絞らないとワークエリア全部が Lossless AVI で書き出されて数百MB→共有への
    // コピーだけで数分かかる。max_frames > 0 のときはAEレンダー尺も max_frames/fps
    // 相当に切り詰める (+1フレーム余裕。DGX側は job.json の max_frames で最終決定)。
    function capDurByMaxFrames(comp, dur) {
        if (gPrefs.maxFrames > 0 && comp.frameRate > 0) {
            var maxDur = (gPrefs.maxFrames + 1) / comp.frameRate;
            if (dur > maxDur) { return maxDur; }
        }
        return dur;
    }

    function sendWorkArea(ui) {
        var comp = getActiveComp();
        if (comp === null) {
            alert(SCRIPT_NAME + ": コンポジションをアクティブにしてください。");
            return;
        }
        var waStart = comp.workAreaStart;
        var waDur = comp.workAreaDuration;
        if (waDur <= 0) {
            alert(SCRIPT_NAME + ": ワークエリアの長さが0です。");
            return;
        }
        var renderDur = capDurByMaxFrames(comp, waDur);
        submitJob(comp, waStart, function (destDir) {
            return renderClip(comp, waStart, renderDur, destDir);
        }, ui);
    }

    function sendSelectedLayer(ui) {
        var comp = getActiveComp();
        if (comp === null) {
            alert(SCRIPT_NAME + ": コンポジションをアクティブにしてください。");
            return;
        }
        var sel = comp.selectedLayers;
        if (sel.length !== 1) {
            alert(SCRIPT_NAME + ": AVレイヤーを1つだけ選択してください。");
            return;
        }
        var layer = sel[0];
        if ((layer instanceof CameraLayer) || (layer instanceof LightLayer)) {
            alert(SCRIPT_NAME + ": カメラ/ライトは送信できません。");
            return;
        }
        var inP = layer.inPoint;
        var outP = layer.outPoint;
        if (inP < 0) { inP = 0; }
        if (outP > comp.duration) { outP = comp.duration; }
        var dur = outP - inP;
        if (dur <= 0) {
            alert(SCRIPT_NAME + ": レイヤーのイン/アウト区間が不正です。");
            return;
        }

        // レイヤー単体をテンポラリコンポへコピーしてレンダリング
        // (テンポラリコンポの時刻0 = 元コンポの inP。親子付け/トラックマット等の文脈は運ばれない点に注意)
        // 【実機知見 2026-07-12 v1.0.4】rq.render() を app.beginUndoGroup/endUndoGroup の
        //  内側で呼ぶと AE 内部の undo 管理と衝突して「取り消しのグループが一致しません」警告が
        //  出た後 AE がハングする。setup→closeUndo→render→cleanup の順に必ず分解すること。
        var renderDur = capDurByMaxFrames(comp, dur);
        submitJob(comp, inP, function (destDir) {
            var tmp = null;
            var setupErr = null;
            app.beginUndoGroup(SCRIPT_NAME + " temp comp");
            try {
                tmp = app.project.items.addComp(
                    "DGXBridge_tmp", comp.width, comp.height, comp.pixelAspect, renderDur, comp.frameRate);
                layer.copyToComp(tmp);
                var nl = tmp.layer(1);
                nl.startTime = layer.startTime - inP;
                nl.enabled = true;
            } catch (eSetup) {
                setupErr = eSetup;
            }
            app.endUndoGroup(); // ★ render 前に必ず閉じる
            if (setupErr !== null) {
                try { if (tmp !== null) { tmp.remove(); } } catch (eRmTmp) {}
                alert(SCRIPT_NAME + ": " + setupErr.toString());
                return null;
            }
            var result = null;
            try {
                result = renderClip(tmp, 0, renderDur, destDir); // ★ undo group の外で
            } catch (eRender) {
                alert(SCRIPT_NAME + ": " + eRender.toString());
                result = null;
            }
            try { if (tmp !== null) { tmp.remove(); } } catch (eRmTmp2) {}
            return result;
        }, ui);
    }

    // ==================== 結果の取り込み ====================
    function findCompForJob(job) {
        var i, it;
        // まず id で探す(同一セッション内は確実)。AE再起動後は id が変わることがあるので名前でフォールバック
        for (i = 1; i <= app.project.numItems; i++) {
            it = app.project.item(i);
            if (it instanceof CompItem && it.id === job.compId) { return it; }
        }
        for (i = 1; i <= app.project.numItems; i++) {
            it = app.project.item(i);
            if (it instanceof CompItem && it.name === job.compName) { return it; }
        }
        return null;
    }

    function ensureBin(name, parent) {
        var i, it;
        for (i = 1; i <= app.project.numItems; i++) {
            it = app.project.item(i);
            // 注: ExtendScript の DOM オブジェクトは === で同一項目でも false になり得るため id 比較
            if (it instanceof FolderItem && it.name === name &&
                it.parentFolder !== null && it.parentFolder.id === parent.id) {
                return it;
            }
        }
        var f = app.project.items.addFolder(name);
        f.parentFolder = parent;
        return f;
    }

    function importFootage(path) {
        var f = new File(path);
        if (!f.exists) { return null; }
        var io = new ImportOptions(f);
        try {
            if (io.canImportAs(ImportAsType.FOOTAGE)) {
                io.importAs = ImportAsType.FOOTAGE;
            }
        } catch (eIo) {}
        return app.project.importFile(io);
    }

    // 結果を読み込む。返り値: 取り込めたファイル数(fg配置は別途)。例外は投げず ui に報告。
    function importResults(job, ui) {
        var dir = outboxJobDir(job.id);
        var okCount = 0;
        var fgItem = null;
        var bgItem = null;
        var errs = [];
        var i;

        app.beginUndoGroup(SCRIPT_NAME + " import " + job.id);
        try {
            var rootBin = ensureBin("DGX", app.project.rootFolder);
            var jobBin = ensureBin(job.id, rootBin);

            // 【実機知見 2026-07-12】UNC上のProResを直接インポートすると、以後の
            // プレビューが常にSMBストリーミングになりAE全体が重くなる。
            // ローカルキャッシュへコピーしてからインポートする
            var cacheDir = joinPath(joinPath(Folder.myDocuments.fsName, "DGXBridgeCache"), job.id);
            var useCache = (ensureFolder(cacheDir) !== null);
            for (i = 0; i < RESULT_FILES.length; i++) {
                try {
                    var srcPath = joinPath(dir, RESULT_FILES[i]);
                    var impPath = srcPath;
                    if (useCache && (new File(srcPath)).exists) {
                        var cachePath = joinPath(cacheDir, RESULT_FILES[i]);
                        if (copyFileRobust(srcPath, cachePath) !== null) {
                            impPath = cachePath;
                        }
                    }
                    var item = importFootage(impPath);
                    if (item !== null) {
                        item.parentFolder = jobBin;
                        okCount++;
                        if (i === RESULT_FG_INDEX) { fgItem = item; }
                        if (i === RESULT_BG_INDEX) { bgItem = item; }
                    } else {
                        errs[errs.length] = RESULT_FILES[i] + " 無し";
                    }
                } catch (eImp) {
                    errs[errs.length] = RESULT_FILES[i] + ": " + eImp.toString();
                }
            }

            // bg→fg の順でソースコンポへ配置 (fgが最前面・bgがその直下。
            // 元動画レイヤーの上に「bgで実写を差し替え+fgでキャラ」が重なる構成)
            if (fgItem !== null || bgItem !== null) {
                try {
                    var comp = findCompForJob(job);
                    if (comp !== null) {
                        if (bgItem !== null) {
                            var lyrBg = comp.layers.add(bgItem);
                            lyrBg.startTime = job.spanStart;
                            lyrBg.name = "DGX bg " + job.id;
                        }
                        if (fgItem !== null) {
                            var lyrFg = comp.layers.add(fgItem); // 最前面(index 1)
                            lyrFg.startTime = job.spanStart;
                            lyrFg.name = "DGX fg " + job.id;
                        }
                    } else {
                        errs[errs.length] = "ソースコンポが見つからず配置をスキップ(ビンには読み込み済み)";
                    }
                } catch (eLay) {
                    errs[errs.length] = "レイヤー配置失敗: " + eLay.toString();
                }
            }
        } catch (eBin) {
            errs[errs.length] = eBin.toString();
        } finally {
            app.endUndoGroup();
        }

        if (okCount > 0) {
            job.state = ST_IMPORTED;
            job.statusText = "取り込み完了 " + okCount + "/" + RESULT_FILES.length +
                (errs.length > 0 ? " (一部失敗)" : "");
        } else {
            job.state = ST_DONE_NOIMPORT;
            job.statusText = "完了(取り込み失敗)";
        }
        saveJobs();
        if (errs.length > 0) {
            ui.setStatus(job.id + ": " + errs.join(" / "));
        } else {
            ui.setStatus(job.id + ": 取り込み完了");
        }
        return okCount;
    }

    // ==================== ポーリング ====================
    // 【DGX側スキーマ実測】DGX は起動直後の一瞬 eta_min / eta_sec に null を書くことがある。
    //  JSONの null は JS の null になり `!== undefined` を通過してしまう → "nullmin" と誤表示。
    //  数値かつ >=0 のみを有効値として扱う hasNum() を全ステータス表示で使う。
    function hasNum(v) {
        if (v === null || v === undefined) { return false; }
        var n = Number(v);
        return !isNaN(n);
    }
    function hasStr(v) {
        if (v === null || v === undefined) { return false; }
        return String(v) !== "";
    }

    // 秒を "M:SS" or "H:MM:SS" 形式に。3600秒未満なら "M:SS"、以上は "H:MM:SS"
    function fmtSec(sec) {
        sec = Math.floor(Number(sec));
        if (isNaN(sec) || sec < 0) { return "?"; }
        var h = Math.floor(sec / 3600);
        var m = Math.floor((sec % 3600) / 60);
        var s = sec % 60;
        var ss = (s < 10 ? "0" : "") + s;
        var mm = (h > 0 && m < 10 ? "0" : "") + m;
        return (h > 0) ? (h + ":" + mm + ":" + ss) : (m + ":" + ss);
    }

    function statusToText(st) {
        // 【DGX側スキーマ 2026-07-12 実測】:
        // {"state":"running","chunk":0,"chunks":1,"frames_done":8,"frames_total":20,
        //  "eta_sec":330,"started":1783836738.88,"updated":1783836739.03,"error":null,"eta_min":6}
        var parts = [];
        try {
            if (hasStr(st.state)) { parts[parts.length] = String(st.state); }
            if (hasNum(st.chunk) && hasNum(st.chunks)) {
                parts[parts.length] = "chunk " + st.chunk + "/" + st.chunks;
            }
            if (hasNum(st.frames_done) && hasNum(st.frames_total)) {
                parts[parts.length] = "frame " + st.frames_done + "/" + st.frames_total;
            }
            if (hasNum(st.started) && hasNum(st.updated)) {
                var elapsed = Number(st.updated) - Number(st.started);
                if (elapsed >= 0) {
                    parts[parts.length] = "経過" + fmtSec(elapsed);
                }
            }
            if (hasNum(st.eta_sec)) {
                parts[parts.length] = "残り" + fmtSec(st.eta_sec);
            } else if (hasNum(st.eta_min)) {
                parts[parts.length] = "残り" + st.eta_min + "分";
            }
            if (hasStr(st.message)) {
                parts[parts.length] = String(st.message);
            }
            if (hasStr(st.progress) && parts.length === 0) {
                parts[parts.length] = String(st.progress);
            }
        } catch (eSt) {}
        return (parts.length === 0) ? "待機中" : parts.join(" ");
    }

    function isJobFailedStatus(st) {
        if (st === null) { return false; }
        var v = "";
        try { v = String(st.state).toLowerCase(); } catch (eF) { v = ""; }
        return (v === "error" || v === "failed");
    }

    // 1ジョブ分のポーリング。状態が変わったら true
    function pollJob(job, ui) {
        if (job.state === ST_IMPORTED || job.state === ST_FAILED) { return false; }
        var dir = outboxJobDir(job.id);
        var changed = false;

        try {
            if ((new File(joinPath(dir, FILE_ERROR))).exists) {
                job.state = ST_FAILED;
                job.statusText = "エラー(DGX側)";
                saveJobs();
                return true;
            }

            var st = readJsonFile(joinPath(dir, FILE_STATUS));
            if (st !== null) {
                if (isJobFailedStatus(st)) {
                    job.state = ST_FAILED;
                    job.statusText = "エラー: " + statusToText(st);
                    saveJobs();
                    return true;
                }
                var txt = statusToText(st);
                if (txt !== job.statusText) {
                    job.statusText = txt;
                    changed = true;
                }
            }

            if ((new File(joinPath(dir, FILE_DONE))).exists) {
                if (job.state === ST_SENT) {
                    job.state = ST_DONE_NOIMPORT;
                    job.statusText = "完了 → 取り込み中...";
                    ui.refreshJobList();
                    importResults(job, ui); // 自動取り込み(内部で state 更新+saveJobs)
                    changed = true;
                }
            }
        } catch (ePoll) {
            // 共有フォルダ切断等。次回に再試行
        }
        return changed;
    }

    function pollAll(ui) {
        var changed = false;
        var i;
        if (!bridgeOk()) { return; }
        for (i = 0; i < gJobs.length; i++) {
            if (pollJob(gJobs[i], ui)) { changed = true; }
        }
        if (changed) { ui.refreshJobList(); }
    }

    // ==================== UI ====================
    function stateLabel(job) {
        if (job.state === ST_IMPORTED) { return "取込済"; }
        if (job.state === ST_FAILED) { return "失敗"; }
        if (job.state === ST_DONE_NOIMPORT) { return "完了(未取込)"; }
        return job.statusText === "" ? "処理待ち" : job.statusText;
    }

    function buildUI(thisObj) {
        var pal = (thisObj instanceof Panel)
            ? thisObj
            : new Window("palette", SCRIPT_NAME + " v" + VERSION, undefined, { resizeable: true });
        pal.orientation = "column";
        pal.alignChildren = ["fill", "top"];
        pal.spacing = 4;
        pal.margins = 8;

        // ---- 接続 ----
        var pnlConn = pal.add("panel", undefined, "ブリッジフォルダ (\\\\DGX\\vlog2anime 等)");
        pnlConn.orientation = "row";
        pnlConn.alignChildren = ["fill", "center"];
        pnlConn.spacing = 4;
        pnlConn.margins = 8;
        var etBridge = pnlConn.add("edittext", undefined, gPrefs.bridgePath);
        etBridge.alignment = ["fill", "center"];
        etBridge.helpTip = "inbox/ outbox/ presets.json を含む共有フォルダ。UNC推奨";
        var btnBrowse = pnlConn.add("button", undefined, "参照");
        btnBrowse.maximumSize.width = 50;

        // ---- ジョブ設定 ----
        var pnlSet = pal.add("panel", undefined, "ジョブ設定");
        pnlSet.orientation = "column";
        pnlSet.alignChildren = ["fill", "top"];
        pnlSet.spacing = 4;
        pnlSet.margins = 8;

        var r1 = pnlSet.add("group");
        r1.orientation = "row";
        r1.add("statictext", undefined, "プリセット");
        var ddPreset = r1.add("dropdownlist", undefined, [DEFAULT_PRESET]);
        ddPreset.minimumSize.width = 110;
        ddPreset.helpTip = "presets.json のキーから選択";
        var etPreset = r1.add("edittext", undefined, gPrefs.preset);
        etPreset.alignment = ["fill", "center"];
        etPreset.helpTip = "この欄が実際に送信される値(自由入力可)";
        var btnReload = r1.add("button", undefined, "再読込");
        btnReload.maximumSize.width = 60;
        btnReload.helpTip = "presets.json を再読み込み";

        var r2 = pnlSet.add("group");
        r2.orientation = "row";
        r2.add("statictext", undefined, "向き");
        var ddOrient = r2.add("dropdownlist", undefined, ORIENT_LABELS);
        ddOrient.selection = gPrefs.orientIndex;
        r2.add("statictext", undefined, "最大フレーム");
        var etMaxF = r2.add("edittext", undefined, String(gPrefs.maxFrames));
        etMaxF.characters = 6;
        etMaxF.helpTip = "0=全フレーム。スモークテストは 61 等の小さい値に";

        var r3 = pnlSet.add("group");
        r3.orientation = "row";
        r3.alignChildren = ["fill", "center"];
        r3.add("statictext", undefined, "追加プロンプト");
        var etPrompt = r3.add("edittext", undefined, gPrefs.promptExtra);
        etPrompt.alignment = ["fill", "center"];
        etPrompt.helpTip = "プリセットのプロンプトに追記される任意テキスト";

        // ---- 送信 ----
        var grpSend = pal.add("group");
        grpSend.orientation = "row";
        grpSend.alignChildren = ["fill", "center"];
        var btnSendWA = grpSend.add("button", undefined, "ワークエリアを送信");
        btnSendWA.alignment = ["fill", "center"];
        btnSendWA.helpTip = "アクティブコンポのワークエリアをレンダリングして投函";
        var btnSendLayer = grpSend.add("button", undefined, "選択レイヤーを送信");
        btnSendLayer.alignment = ["fill", "center"];
        btnSendLayer.helpTip = "選択AVレイヤーのイン/アウト区間を単体レンダリングして投函";

        // ---- ジョブ一覧 ----
        var pnlJobs = pal.add("panel", undefined, "ジョブ");
        pnlJobs.orientation = "column";
        pnlJobs.alignChildren = ["fill", "fill"];
        pnlJobs.spacing = 4;
        pnlJobs.margins = 8;
        pnlJobs.alignment = ["fill", "fill"];
        var lbJobs = pnlJobs.add("listbox", undefined, []);
        lbJobs.minimumSize.height = 100;
        lbJobs.alignment = ["fill", "fill"];
        var grpJobBtn = pnlJobs.add("group");
        grpJobBtn.orientation = "row";
        grpJobBtn.alignment = ["fill", "bottom"];
        var btnImport = grpJobBtn.add("button", undefined, "結果を読み込み");
        btnImport.helpTip = "選択ジョブの結果を(再)取り込み。done.flag が必要";
        var btnClear = grpJobBtn.add("button", undefined, "終了ジョブを消去");
        btnClear.helpTip = "取込済/失敗のジョブをリストから外す(ファイルは消さない)";

        var stStatus = pal.add("statictext", undefined, "待機中");
        stStatus.alignment = ["fill", "bottom"];

        // ---- UIヘルパー ----
        var ui = {};
        ui.setStatus = function (msg) {
            try { stStatus.text = String(msg); } catch (eSs) {}
        };
        ui.refreshJobList = function () {
            try {
                var keepIdx = (lbJobs.selection !== null) ? lbJobs.selection.index : -1;
                lbJobs.removeAll();
                var i;
                for (i = 0; i < gJobs.length; i++) {
                    lbJobs.add("item", gJobs[i].id + "   [" + stateLabel(gJobs[i]) + "]");
                }
                if (keepIdx >= 0 && keepIdx < lbJobs.items.length) {
                    lbJobs.selection = keepIdx;
                }
            } catch (eRl) {}
        };
        ui.reloadPresets = function () {
            var names = loadPresetNames();
            ddPreset.removeAll();
            var i;
            if (names !== null) {
                for (i = 0; i < names.length; i++) { ddPreset.add("item", names[i]); }
                ddPreset.enabled = true;
                ui.setStatus("v" + VERSION + " / presets.json: " + names.length + "件");
                // 現在値がリストにあれば選択表示を同期
                for (i = 0; i < names.length; i++) {
                    if (names[i] === gPrefs.preset) { ddPreset.selection = i; break; }
                }
            } else {
                ddPreset.add("item", DEFAULT_PRESET);
                ddPreset.enabled = false;
                // 診断: どのパスをどう失敗したか可視化する
                var diagP = bridgeRoot();
                var diagEx = false;
                try { diagEx = (diagP !== null) && (new Folder(diagP)).exists; } catch (eDg) {}
                ui.setStatus("presets.json 読めず: " +
                             (diagP === null ? "(パス未設定)" : diagP) +
                             " [folder.exists=" + diagEx + "]");
            }
        };

        function pullPrefsFromUI() {
            gPrefs.bridgePath = etBridge.text;
            gPrefs.preset = etPreset.text;
            gPrefs.orientIndex = (ddOrient.selection !== null) ? ddOrient.selection.index : 0;
            gPrefs.maxFrames = parseIntSafe(etMaxF.text, 0);
            if (gPrefs.maxFrames < 0) { gPrefs.maxFrames = 0; }
            gPrefs.promptExtra = etPrompt.text;
            savePrefs();
        }

        // ---- イベント ----
        etBridge.onChange = function () {
            pullPrefsFromUI();
            ui.reloadPresets();
        };
        btnBrowse.onClick = function () {
            var f = Folder.selectDialog("ブリッジフォルダを選択");
            if (f !== null) {
                etBridge.text = normPath(f.fsName);
                pullPrefsFromUI();
                ui.reloadPresets();
            }
        };
        ddPreset.onChange = function () {
            if (ddPreset.selection !== null && ddPreset.enabled) {
                etPreset.text = ddPreset.selection.text;
                pullPrefsFromUI();
            }
        };
        btnReload.onClick = function () {
            pullPrefsFromUI();
            ui.reloadPresets();
        };
        btnSendWA.onClick = function () {
            pullPrefsFromUI();
            try {
                sendWorkArea(ui);
            } catch (eWa) {
                alert(SCRIPT_NAME + ": " + eWa.toString());
            }
        };
        btnSendLayer.onClick = function () {
            pullPrefsFromUI();
            try {
                sendSelectedLayer(ui);
            } catch (eSl) {
                alert(SCRIPT_NAME + ": " + eSl.toString());
            }
        };
        btnImport.onClick = function () {
            if (lbJobs.selection === null) {
                alert(SCRIPT_NAME + ": ジョブを選択してください。");
                return;
            }
            var job = gJobs[lbJobs.selection.index];
            if (job === undefined) { return; }
            if (!(new File(joinPath(outboxJobDir(job.id), FILE_DONE))).exists) {
                alert(SCRIPT_NAME + ": " + job.id + " はまだ完了していません(done.flag 無し)。");
                return;
            }
            try {
                importResults(job, ui);
            } catch (eImp2) {
                alert(SCRIPT_NAME + ": " + eImp2.toString());
            }
            ui.refreshJobList();
        };
        btnClear.onClick = function () {
            var kept = [];
            var i;
            for (i = 0; i < gJobs.length; i++) {
                if (gJobs[i].state !== ST_IMPORTED && gJobs[i].state !== ST_FAILED) {
                    kept[kept.length] = gJobs[i];
                }
            }
            gJobs = kept;
            saveJobs();
            ui.refreshJobList();
        };

        pal.layout.layout(true);
        pal.layout.resize();
        pal.onResizing = pal.onResize = function () { this.layout.resize(); };
        if (pal instanceof Window) {
            pal.onClose = function () {
                stopPolling();
            };
        }

        pal.dgxUi = ui;
        return pal;
    }

    // ==================== ポーリングタスク ====================
    // scheduleTask は文字列を評価するのでグローバル経由で自分を呼ぶ。
    // 同一セッションでパネルを開き直した場合は前のタスクをキャンセルして張り替える。
    var gPanel = null;

    function stopPolling() {
        try {
            if ($.global.MVK_DGXBridge_taskId !== undefined && $.global.MVK_DGXBridge_taskId !== 0) {
                app.cancelTask($.global.MVK_DGXBridge_taskId);
            }
        } catch (eCt) {}
        $.global.MVK_DGXBridge_taskId = 0;
    }

    function startPolling() {
        stopPolling();
        $.global.MVK_DGXBridge_tick = function () {
            try {
                if (gPanel === null || gPanel.dgxUi === undefined) {
                    stopPolling();
                    return;
                }
                // 閉じられたパネル/破棄済みウィンドウの検出(参照が死んでいれば例外)
                var alive = false;
                try { alive = (gPanel.visible === true || gPanel.visible === false); } catch (eV) { alive = false; }
                if (!alive) {
                    stopPolling();
                    return;
                }
                pollAll(gPanel.dgxUi);
            } catch (eTick) {
                // ポーリングは静かに失敗して次回へ
            }
        };
        try {
            $.global.MVK_DGXBridge_taskId =
                app.scheduleTask("if ($.global.MVK_DGXBridge_tick) { $.global.MVK_DGXBridge_tick(); }", POLL_MS, true);
        } catch (eSch) {
            $.global.MVK_DGXBridge_taskId = 0;
        }
    }

    // ==================== 起動 ====================
    // 起動時エラーは必ず可視化する (無言で空パネルになる事故のデバッグ用)
    try {
        loadPrefs();
        loadJobs();
        gPanel = buildUI(thisObj);
        gPanel.dgxUi.reloadPresets();
        gPanel.dgxUi.refreshJobList();
        startPolling();
        if (gPanel instanceof Window) {
            gPanel.center();
            gPanel.show();
        }
    } catch (eBoot) {
        alert(SCRIPT_NAME + " 起動エラー:\n" +
              (eBoot.message || String(eBoot)) +
              "\nline: " + (eBoot.line !== undefined ? eBoot.line : "?") +
              "\nfile: " + (eBoot.fileName !== undefined ? eBoot.fileName : "?"));
    }
})(this);

/*
====================================================================
要実機確認リスト (Windows + AE 2024/2025) — 全項目未検証
--------------------------------------------------------------------
優先度高:
 1. 出力モジュールテンプレート:
    - 日本語版AEの標準ロスレスの正確な名前(「ロスレス圧縮」想定。違えば
      pickOutputTemplate() の exact 配列に追記)。
    - applyTemplate() 後に om.file を代入する順序で拡張子が保持されるか。
    - Lossless(AVI, RGB)で DGX 側 ffmpeg が読めるか(通常は読める)。
 2. renderQueue まわり:
    - 既存キュー項目の render=false 退避→復元が RQItemStatus.QUEUED 以外
      (NEEDS_OUTPUT等)の項目で例外を出さないか。
    - rq.render() 完了後の rqi.status が DONE になるか(中断時 USER_STOPPED)。
    - rqi.remove() が DONE 状態で通るか。
 3. UNC パス: File("//DGX/vlog2anime/...") の読み書き。AE のプロセス権限で
    共有への書き込みができるか。ダメならドライブレター割当(Z:)で回避。
優先度中:
 4. scheduleTask のライフサイクル: ドッキングパネルを閉じたときに visible
    参照が例外になりタスクが自己キャンセルされるか(残留してもtry/catchで
    無害のはずだが確認)。パネル開き直しで二重ポーリングにならないか。
 5. copyToComp によるレイヤー単体レンダリング:
    - 親子付け・トラックマット・調整レイヤー文脈は運ばれない(仕様として
      LIMITATIONS.md に記載)。startTime = layer.startTime - inPoint の
      整合(タイムリマップ使用レイヤーで要確認)。
 6. コンポ ID の永続性: AE再起動後 item.id が変わる場合があるため名前
    フォールバックを実装済み。同名コンポが複数あると先勝ち。
優先度低:
 7. listbox のスクロール位置がポーリング更新(removeAll→再構築)で先頭に
    戻る可能性。実害があれば差分更新に変更。
 8. レンダリング中(rq.render()ブロッキング中)は statictext の再描画が
    効かない可能性(進捗はAE標準のレンダリングダイアログで見える)。
 9. app.settings の値にパイプ文字等を含むコンポ名 → sanitize 済みだが確認。
====================================================================
*/
