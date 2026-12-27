
#!/usr/bin/env python3
"""mediaarchiver-gui - thin local web client over the media-archiver CLIs.

DESIGN decision 19 / section 3.5: the CLI stays the engine; the GUI is a
thin, replaceable client. Python 3.8+ STANDARD LIBRARY ONLY - the browser
does all image decoding, so no Pillow, no installs, and it runs on
Windows, macOS and Linux alike (decision 23).

Run:    python3 mediaarchiver-gui.py [port]
Open:   http://127.0.0.1:8765   (loopback ONLY - never expose this server)

v1 scope:
  - Run tab: path settings, one-click runs of scan / resolve / pull /
    finalize / cloudsync with live streaming output. Commands are
    assembled SERVER-side from whitelisted tools and form fields; the
    browser never sends executable strings (propose/confirm boundary).
  - Browse tab: load a manifests directory, filter records by disk,
    stage, name, EXIF presence, metadata blocks; click a photo to
    preview it straight from its source disk.
  - Assist tab: an AI assistant pane. If MISTRAL_API_KEY is set it
    proposes the right pipeline invocation (which you then run via the
    same validated path); without a key it gives local command help.
    It can propose; only YOU press Run.
"""

import hashlib
import json
import mimetypes
import re
import os
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "2.0 (2026-12-28)"
DEFAULT_PORT = 8765
STATE_FILE = os.path.join(os.path.expanduser("~"), ".mediaarchiver-gui.json")

TOOL_HELP = {
    "scan": "Scan (enumerate) a source disk: diskindexer.exe <root> <outDir> [label] [cfg]. Metadata only, no reads.",
    "resolve": "Global dedup resolve over a manifests dir: diskindexer.exe --resolve <dir>. Leave --no-confirm off for the full stage-3 gold harvest.",
    "pull": "Verified, dedup-aware copy: diskpuller.py pull --manifest <glob> --src-root <src> --dest <dest> --state <state.jsonl>.",
    "finalize": "Metadata + EXIF reorganize + SQLite build: diskpuller.py finalize --dest <dest> --state <state> --db <db> --cfg <cfg>.",
    "cloudsync": "Dedup cloud upload prep: cloudsync.py --remote <remote> --source <path:subpath> --out <dir> --cfg <cfg> [--md5-remote registry] [--trash-remote trash].",
}

# ---------------------------------------------------------------- state --

def detect_defaults():
    # installer-lite: after a git pull, the tools sit next to the gui - detect them
    here = os.path.dirname(os.path.abspath(__file__))
    cands = {
        "diskindexer": [os.path.join(here, "..", "indexer", "diskindexer.exe"),
                        os.path.join(here, "..", "diskindexer.exe"),
                        os.path.join(here, "diskindexer.exe"), "diskindexer.exe"],
        "diskpuller": [os.path.join(here, "..", "puller", "diskpuller.py"),
                       os.path.join(here, "diskpuller.py")],
        "cloudsync": [os.path.join(here, "..", "puller", "cloudsync.py"),
                      os.path.join(here, "cloudsync.py")],
        "localindex": [os.path.join(here, "..", "puller", "localindex.py"),
                       os.path.join(here, "localindex.py")],
        "cfg": [os.path.join(here, "..", "mediatypes.cfg"),
                os.path.join(here, "mediatypes.cfg"), "mediatypes.cfg"],
    }
    try:
        import shutil
        rc = shutil.which("rclone")
        if rc:
            out["rclone"] = rc
    except Exception:
        pass
    out = {}
    for k, paths in cands.items():
        for path in paths:
            if os.path.isfile(path):
                out[k] = os.path.normpath(path)
                break
    return out

def apply_defaults():
    changed = False
    for k, v in detect_defaults().items():
        if not SAVED.get(k):
            SAVED[k] = v
            changed = True
    if changed:
        save_saved(SAVED)

def load_saved():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_saved(st):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=1)
    except Exception:
        pass

SAVED = load_saved()
apply_defaults()

def _secret_values():
    # env values that look like credentials never reach the output console
    out = []
    for k, v in os.environ.items():
        if len(v) >= 8 and any(t in k.upper()
                               for t in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
            out.append(v)
    return out

SECRETS = _secret_values()

def redact(text):
    for sec in SECRETS:
        if sec in text:
            text = text.replace(sec, "[REDACTED]")
    return text

class RunState:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.lines = []
        self.seq = 0
        self.running = False
        self.exit_code = None
        self.cmd = None

RUN = RunState()

def run_lines(text):
    text = redact(text)
    with RUN.lock:
        RUN.seq += 1
        RUN.lines.append((RUN.seq, text))
        if len(RUN.lines) > 4000:
            RUN.lines = RUN.lines[-2000:]

def start_internal(fn, label):
    with RUN.lock:
        if RUN.running:
            return False, "a run is already active"
        RUN.running = True
        RUN.exit_code = None
        RUN.cmd = [label]
    run_lines("GUI RUN: " + label)
    def worker():
        code = 0
        try:
            fn()
        except Exception as e:
            run_lines("GUI ERROR: " + str(e))
            code = 1
        finally:
            with RUN.lock:
                RUN.running = False
                RUN.exit_code = code
            run_lines("EXIT CODE: %d" % code)
    threading.Thread(target=worker, daemon=True).start()
    return True, "started"

PACKAGE_README = ("mediaarchiver portable bundle\n"
    "=============================\n"
    "Everything needed to continue the archive work on another computer\n"
    "(the backup disk is movable):\n\n"
    "  software/   the whole repo: indexer, puller, cloudsync, gui,\n"
    "              DESIGN.md, RUNBOOK.md, mediatypes.cfg, tests\n"
    "  manifests/  manifests from the last scrape\n"
    "  state/      copy-state (copied.jsonl)\n"
    "  index/      index.db (the catalog of the archive)\n\n"
    "Restore: open a terminal in software/gui and run:\n"
    "    python3 mediaarchiver-gui.py\n"
    "The media archive itself lives on this disk per the runbook.\n"
    "Generated by mediaarchiver-gui %s.\n") % VERSION

def do_package(dest):
    import shutil
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.normpath(os.path.join(here, ".."))
    base = os.path.join(dest, "mediaarchiver")
    os.makedirs(base, exist_ok=True)
    soft = os.path.join(base, "software")
    if os.path.isdir(soft):
        shutil.rmtree(soft)
    run_lines("copying the repo -> software/ (.git excluded) ...")
    shutil.copytree(repo, soft, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
    run_lines("software/ done")
    md = SAVED.get("manifests_dir", "")
    if md and os.path.isdir(md):
        shutil.copytree(md, os.path.join(base, "manifests"), dirs_exist_ok=True)
        run_lines("manifests/ done")
    for key, name in (("state_file", "state"), ("db_path", "index")):
        path = SAVED.get(key, "")
        if path and os.path.isfile(path):
            d = os.path.join(base, name)
            os.makedirs(d, exist_ok=True)
            shutil.copy2(path, os.path.join(d, os.path.basename(path)))
            run_lines("%s/ done (from %s)" % (name, path))
    with open(os.path.join(base, "README.txt"), "w", encoding="utf-8") as f:
        f.write(PACKAGE_README)
    run_lines("README.txt written")
    run_lines("PACKAGE DONE -> " + base)

def start_run(cmd, cwd):
    with RUN.lock:
        if RUN.running:
            return False, "a run is already active"
        RUN.running = True
        RUN.exit_code = None
        RUN.cmd = list(cmd)
    run_lines("GUI RUN: " + " ".join(cmd))
    def worker():
        try:
            p = subprocess.Popen(cmd, cwd=cwd or None,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, errors="replace", bufsize=1)
            with RUN.lock:
                RUN.proc = p
            for line in p.stdout:
                run_lines(line.rstrip("\n"))
            code = p.wait()
            with RUN.lock:
                RUN.exit_code = code
            run_lines("EXIT CODE: %d" % code)
        except Exception as e:
            run_lines("GUI ERROR: " + str(e))
            with RUN.lock:
                RUN.exit_code = -1
        finally:
            with RUN.lock:
                RUN.running = False
                RUN.proc = None
    threading.Thread(target=worker, daemon=True).start()
    return True, "started"

# ---------------------------------------------------- command assembly --

def build_cmd(tool, a):
    """Server-side assembly from whitelisted tools. Never trust client strings."""
    s = SAVED
    di = s.get("diskindexer", "diskindexer.exe")
    dp = s.get("diskpuller", "diskpuller.py")
    cs = s.get("cloudsync", "cloudsync.py")
    if tool == "scan":
        if sys.platform == "win32":
            c = [di, a.get("root", ""), a.get("outdir", "")]
            if a.get("label"):
                c.append(a["label"])
            if a.get("cfg"):
                c.append(a["cfg"])
            return c, a.get("outdir")
        # Linux/macOS: localindex.py is the scanner (decision 23)
        li = s.get("localindex", "localindex.py")
        try:
            threads = max(1, min(16, int(a.get("threads", 2))))
        except Exception:
            threads = 2
        c = [sys.executable, li, "--root", a.get("root", ""),
             "--out", a.get("outdir", ""), "--threads", str(threads)]
        if a.get("label"):
            c += ["--label", a["label"]]
        if a.get("state"):
            c += ["--state", a["state"]]
        if a.get("cfg"):
            c += ["--cfg", a["cfg"]]
        if a.get("duplicates"):
            c += ["--duplicates", a["duplicates"]]
        return c, a.get("outdir")
    if tool == "resolve":
        c = [di, "--resolve", a.get("manifests", "")]
        if a.get("no_confirm"):
            c.append("--no-confirm")
        return c, None
    if tool == "pull":
        c = [sys.executable, dp, "pull", "--manifest", a.get("manifest_glob", ""),
             "--src-root", a.get("src_root", ""), "--dest", a.get("dest", ""),
             "--state", a.get("state", "")]
        if a.get("allow_unconfirmed"):
            c.append("--allow-unconfirmed")
        return c, None
    if tool == "finalize":
        return [sys.executable, dp, "finalize", "--dest", a.get("dest", ""),
                "--state", a.get("state", ""), "--db", a.get("db", ""),
                "--cfg", a.get("cfg", "mediatypes.cfg")], None
    if tool == "cloudsync":
        try:
            threads = max(1, min(16, int(a.get("threads", 4))))
        except Exception:
            threads = 4
        c = [sys.executable, cs, "--remote", a.get("remote", ""),
             "--source", a.get("source", ""), "--out", a.get("out", ""),
             "--cfg", a.get("cfg", "mediatypes.cfg"), "--threads", str(threads)]
        if a.get("md5_remote"):
            c += ["--md5-remote", a["md5_remote"]]
        if a.get("trash_remote"):
            c += ["--trash-remote", a["trash_remote"]]
        if a.get("md5_file"):
            c += ["--md5-file", a["md5_file"]]
        if a.get("dedup_remote"):
            c += ["--dedup-remote", a["dedup_remote"]]
        if s.get("rclone") and s.get("rclone") != "rclone":
            c += ["--rclone", s["rclone"]]
        return c, None
    raise ValueError("unknown tool: %r" % tool)

# ------------------------------------------------------- manifest parse --

class ManifestCache:
    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {}

    def get(self, dirpath):
        with self.lock:
            ent = self.cache.get(dirpath)
            stamp = None
            try:
                stamp = os.path.getmtime(dirpath)
            except Exception:
                return None, 0
            if ent and ent[0] == stamp:
                return ent[1], stamp
        disks = []
        for fn in sorted(os.listdir(dirpath)):
            if not (fn.startswith("manifest-") and fn.endswith(".jsonl")):
                continue
            meta = None
            recs = []
            try:
                with open(os.path.join(dirpath, fn), encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            o = json.loads(line)
                        except Exception:
                            continue
                        if o.get("_meta"):
                            meta = o
                            continue
                        recs.append(o)
            except Exception:
                continue
            disks.append({"file": fn, "meta": meta or {}, "records": recs})
        with self.lock:
            self.cache[dirpath] = (stamp, disks)
            return disks, stamp

MCACHE = ManifestCache()

IMG_EXTS = {"jpg", "jpeg", "png", "gif", "bmp", "webp", "tif", "tiff", "heic", "heif"}
VID_EXTS = {"mp4", "mov", "avi", "mts", "m2ts", "m4v", "3gp"}

def ext_of(path):
    i = path.rfind(".")
    return path[i + 1:].lower() if i >= 0 else ""

# -------------------------------------------------------------- assist --

ASSIST_SYSTEM = """You are the assistant pane of mediaarchiver-gui, a GUI over a
family-media migration pipeline. Available invocations (JSON forms the UI can run
through the SAME validated path; never invent other executables):
- {"tool":"scan","args":{"root":"D:\\\\","outdir":"C:\\\\Manifests","label":"D-4A1B2C3D","cfg":"mediatypes.cfg"}}
- {"tool":"resolve","args":{"manifests":"C:\\\\Manifests","no_confirm":false}}
- {"tool":"pull","args":{"manifest_glob":"manifest-*.jsonl","src_root":"src","dest":"archive","state":"state/copied.jsonl","allow_unconfirmed":false}}
- {"tool":"finalize","args":{"dest":"archive","state":"state/copied.jsonl","db":"index.db","cfg":"mediatypes.cfg"}}
- {"tool":"cloudsync","args":{"remote":"jotta:MediaArchive","source":"/mnt/disk:inbox/M-LABEL","out":"~/cloud4t","cfg":"mediatypes.cfg","md5_remote":"jotta:MediaArchive/.md5-registry","trash_remote":"jottatrash:","threads":4}}
Known rules: source disks are read-only; resolve WITHOUT --no-confirm runs the
stage-3 gold harvest (sha+md5+dHash+EXIF); never share rclone configs between
machines. When the user describes a goal, answer briefly, then end with a
fenced ```json block containing the exact {"tool":...,"args":{...}} to run.
If the request is destructive (deletes), say so and do NOT propose it here."""

def assist(prompt, history):
    key = os.environ.get("MISTRAL_API_KEY", "")
    if not key:
        return {"reply": "MISTRAL_API_KEY is not set on this machine, so I am in "
                         "local-help mode. Available tools:\n" +
                         "\n".join("- %s: %s" % kv for kv in TOOL_HELP.items()) +
                         "\n\nAsk me anything anyway; with a key set I can propose "
                         "the exact invocation for you to run.", "proposal": None}
    msgs = [{"role": "system", "content": ASSIST_SYSTEM}]
    for m in history[-6:]:
        msgs.append({"role": m.get("role", "user"), "content": m.get("content", "")})
    msgs.append({"role": "user", "content": prompt})
    body = json.dumps({"model": "mistral-small-latest", "messages": msgs,
                       "max_tokens": 600, "temperature": 0.2}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.mistral.ai/v1/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + key,
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            out = json.loads(r.read().decode("utf-8"))
        reply = out["choices"][0]["message"]["content"]
    except Exception as e:
        return {"reply": "assistant unreachable: %s" % e, "proposal": None}
    proposal = None
    i = reply.find("```json")
    if i >= 0:
        j = reply.find("```", i + 7)
        try:
            proposal = json.loads(reply[i + 7:j].strip())
        except Exception:
            proposal = None
    return {"reply": reply, "proposal": proposal}

# ------------------------------------------------------- runbook render --

def _md_inline(t):
    t = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    t = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"<a href='\2' target='_blank'>\1</a>", t)
    return t

def _md_esc(t):
    return t.replace("&", "&amp;").replace("<", "&lt;")

def md_to_html(text):
    out, in_code = [], False
    for line in text.splitlines():
        if line.startswith("```"):
            out.append("</pre>" if in_code else "<pre>")
            in_code = not in_code
            continue
        if in_code:
            out.append(_md_esc(line))
            continue
        if line.startswith("|"):
            out.append("<p class='trow'>" + _md_inline(_md_esc(line)) + "</p>")
            continue
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            n = min(6, len(m.group(1)))
            out.append("<h%d>%s</h%d>" % (n, _md_inline(_md_esc(m.group(2))), n))
            continue
        m = re.match(r"^\s*[-*]\s+(.*)", line)
        if m:
            out.append("<li>" + _md_inline(_md_esc(m.group(1))) + "</li>")
            continue
        m = re.match(r"^\s*\d+\.\s+(.*)", line)
        if m:
            out.append("<li>" + _md_inline(_md_esc(m.group(1))) + "</li>")
            continue
        if line.strip():
            out.append("<p>" + _md_inline(_md_esc(line)) + "</p>")
    return "\n".join(out)

def find_runbook():
    here = os.path.dirname(os.path.abspath(__file__))
    for c in (os.path.join(here, "RUNBOOK.md"),
              os.path.join(here, "..", "RUNBOOK.md")):
        if os.path.isfile(c):
            return c
    return None

# ----------------------------------------------------------------- http --

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json; charset=utf-8", head=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def forbidden_origin(self):
        # loopback binding does not stop a browser page on another site from
        # issuing requests here (CSRF): require same-origin (or no Origin at
        # all, i.e. curl / same-origin navigation). A remote Origin gets 403.
        origin = self.headers.get("Origin")
        if not origin:
            return False
        try:
            u = urllib.parse.urlparse(origin)
        except Exception:
            return True
        return u.hostname not in ("127.0.0.1", "localhost")

    def do_HEAD(self):
        self.reply(200, b"", head=True)

    def do_GET(self):
        if self.forbidden_origin():
            self.reply(403, json.dumps({"error": "cross-origin refused"}))
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/" or u.path == "/index.html":
            self.reply(200, PAGE, "text/html; charset=utf-8")
            return
        if u.path == "/api/state":
            cfg = SAVED.get("cfg", "")
            cfg_sha = None
            if cfg and os.path.isfile(cfg):
                h = hashlib.sha256()
                with open(cfg, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
                cfg_sha = h.hexdigest()
            self.reply(200, json.dumps({
                "version": VERSION, "saved": SAVED, "cfg": cfg,
                "cfg_sha256": cfg_sha, "platform": sys.platform,
                "tools": {k: bool(SAVED.get(k)) for k in
                          ("diskindexer", "diskpuller", "cloudsync")}}))
            return
        if u.path == "/api/cfg-content":
            cfgp = SAVED.get("cfg", "")
            if not cfgp:
                self.reply(200, json.dumps({"error": "set the config path in Settings first"}))
            elif not os.path.isfile(cfgp):
                self.reply(200, json.dumps({"error": cfgp + " not found"}))
            else:
                with open(cfgp, encoding="utf-8") as f:
                    self.reply(200, json.dumps({"path": cfgp, "content": f.read()}))
            return
        if u.path == "/api/remotes":
            rc = SAVED.get("rclone", "rclone")
            try:
                proc = subprocess.run([rc, "listremotes"], capture_output=True, text=True, timeout=20)
                remotes = [r.strip() for r in proc.stdout.splitlines() if r.strip()]
                self.reply(200, json.dumps({"remotes": remotes,
                                            "error": (proc.stderr.strip() or None) if proc.returncode else None}))
            except Exception as e:
                self.reply(200, json.dumps({"remotes": [], "error": str(e)}))
            return
        if u.path == "/api/manifests":
            self.api_manifests(q)
            return
        if u.path == "/api/records":
            self.api_records(q)
            return
        if u.path == "/api/fs":
            self.api_fs(q)
            return
        if u.path == "/api/runbook":
            rb = find_runbook()
            if rb:
                with open(rb, encoding="utf-8") as f:
                    self.reply(200, md_to_html(f.read()), "text/html; charset=utf-8")
            else:
                self.reply(200, "<p>RUNBOOK.md not found next to the gui/ folder "
                                "or the repo root. Read it on GitHub: "
                                "<a href='https://github.com/Asgeirs-com/"
                                "Windows-media-archiver' target='_blank'>"
                                "github.com/Asgeirs-com/Windows-media-archiver</a></p>",
                           "text/html; charset=utf-8")
            return
        if u.path == "/api/output":
            self.api_output(q)
            return
        if u.path == "/raw":
            self.serve_raw(q)
            return
        self.reply(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        if self.forbidden_origin():
            self.reply(403, json.dumps({"error": "cross-origin refused"}))
            return
        u = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            self.reply(400, json.dumps({"error": "bad json"}))
            return
        if u.path == "/api/state":
            for k, v in body.items():
                if isinstance(v, str) and len(v) < 4096:
                    SAVED[k] = v
            save_saved(SAVED)
            self.reply(200, json.dumps({"ok": True, "saved": SAVED}))
            return
        if u.path == "/api/cfg-content":
            cfgp = SAVED.get("cfg", "")
            content = body.get("content", "")
            if not cfgp or not isinstance(content, str):
                self.reply(400, json.dumps({"error": "config path not set (Settings)"}))
                return
            bak = None
            if os.path.isfile(cfgp):
                bak = cfgp + ".bak"
                try:
                    os.replace(cfgp, bak)
                except Exception:
                    bak = None
            with open(cfgp, "w", encoding="utf-8") as f:
                f.write(content)
            self.reply(200, json.dumps({"ok": True, "bak": bak}))
            return
        if u.path == "/api/run":
            if RUN.running:
                self.reply(409, json.dumps({"error": "a run is already active"}))
                return
            if body.get("tool") == "package":
                dest = (body.get("args") or {}).get("dest", "")
                if not dest:
                    self.reply(400, json.dumps({"error": "choose a destination folder first"}))
                    return
                ok, msg = start_internal(lambda: do_package(dest), "package -> " + dest)
                self.reply(200 if ok else 409, json.dumps({"ok": ok, "msg": msg,
                                                           "cmd": ["package", dest]}))
                return
            try:
                cmd, cwd = build_cmd(body.get("tool", ""), body.get("args", {}) or {})
            except Exception as e:
                self.reply(400, json.dumps({"error": str(e)}))
                return
            ok, msg = start_run(cmd, cwd)
            self.reply(200 if ok else 409, json.dumps({"ok": ok, "msg": msg,
                                                       "cmd": cmd}))
            return
        if u.path == "/api/assist":
            out = assist(body.get("prompt", ""), body.get("history", []))
            self.reply(200, json.dumps(out))
            return
        self.reply(404, json.dumps({"error": "not found"}))

    # ---- api helpers ----

    def api_manifests(self, q):
        d = (q.get("dir") or [""])[0]
        if not os.path.isdir(d):
            self.reply(200, json.dumps({"disks": [], "error": "not a directory"}))
            return
        disks, _stamp = MCACHE.get(d) or ([], None)
        out = []
        for disk in disks or []:
            meta = disk["meta"]
            stages = {}
            exif = noexif = 0
            for r in disk["records"]:
                stages[r.get("stage", "?")] = stages.get(r.get("stage", "?"), 0) + 1
                b = r.get("blocks")
                if r.get("exif_date"):
                    exif += 1
                elif b is not None:
                    noexif += 1
            out.append({"label": meta.get("disk", disk["file"]), "drive": meta.get("drive"),
                        "root": meta.get("root"), "files": len(disk["records"]),
                        "stages": stages, "exif": exif, "no_exif": noexif})
        self.reply(200, json.dumps({"disks": out}))

    def api_records(self, q):
        d = (q.get("dir") or [""])[0]
        disk = (q.get("disk") or [""])[0]
        stage = (q.get("stage") or [""])[0]
        text = (q.get("q") or [""])[0].lower()
        has = set((q.get("has") or [""])[0].split(","))
        page = max(0, int((q.get("page") or ["0"])[0] or 0))
        per = 200
        disks, _ = MCACHE.get(d) or ([], None)
        rows = []
        total = 0
        for dk in disks or []:
            meta = dk["meta"]
            if disk and meta.get("disk") != disk and dk["file"] != disk:
                continue
            root = meta.get("root") or ""
            for r in dk["records"]:
                if stage and r.get("stage") != stage:
                    continue
                if text and text not in (r.get("path") or "").lower():
                    continue
                b = r.get("blocks")
                if "sha" in has and not r.get("sha256"):
                    continue
                if "exif" in has and not r.get("exif_date"):
                    continue
                if "noexif" in has and not (r.get("exif_date") is None and b):
                    continue
                if "phash" in has and not r.get("phash"):
                    continue
                if "xmp" in has and not (b and "X" in b):
                    continue
                if "err" in has and not r.get("err"):
                    continue
                total += 1
                if page * per <= total - 1 < (page + 1) * per or \
                   (page == 0 and total <= per):
                    e = ext_of(r.get("path") or "")
                    rows.append({"disk": meta.get("disk", dk["file"]), "root": root,
                                 "path": r.get("path"), "stage": r.get("stage"),
                                 "size": r.get("size"), "sha256": (r.get("sha256") or "")[:12],
                                 "md5": (r.get("md5") or "")[:10],
                                 "phash": r.get("phash"), "exif_date": r.get("exif_date"),
                                 "make": r.get("make"), "model": r.get("model"),
                                 "blocks": b, "err": r.get("err"), "ext": e})
        rows = rows[:per]
        self.reply(200, json.dumps({"rows": rows, "total": total, "page": page,
                                    "per": per}))

    def api_fs(self, q):
        # server-side folder picker: the browser cannot hand us absolute paths
        d = (q.get("dir") or [""])[0]
        if not d:
            roots = [os.path.expanduser("~")]
            if sys.platform == "win32":
                for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                    if os.path.isdir(letter + ":\\"):
                        roots.append(letter + ":\\")
            self.reply(200, json.dumps({"dir": "", "parent": None, "entries": roots}))
            return
        parent = os.path.dirname(d.rstrip(os.sep)) or None
        entries = []
        try:
            for name in sorted(os.listdir(d)):
                if name.startswith("."):
                    continue
                try:
                    if os.path.isdir(os.path.join(d, name)):
                        entries.append(name)
                except Exception:
                    pass
        except Exception as e:
            self.reply(200, json.dumps({"dir": d, "parent": parent, "entries": [],
                                        "error": str(e)}))
            return
        self.reply(200, json.dumps({"dir": d, "parent": parent, "entries": entries}))

    def api_output(self, q):
        since = int((q.get("since") or ["0"])[0] or 0)
        with RUN.lock:
            lines = [[s, t] for (s, t) in RUN.lines if s > since]
            out = {"lines": lines, "running": RUN.running,
                   "exit_code": RUN.exit_code, "cmd": RUN.cmd,
                   "last": RUN.seq}
        self.reply(200, json.dumps(out))

    def serve_raw(self, q):
        root = (q.get("root") or [""])[0]
        path = (q.get("path") or [""])[0]
        if not root or not path or "\x00" in path:
            self.reply(400, json.dumps({"error": "root and path required"}))
            return
        # containment: the path must live under the declared root (prevents ../ games)
        rp = os.path.realpath(os.path.join(root, path))
        rr = os.path.realpath(root)
        if not (rp == rr or rp.startswith(rr + os.sep)):
            self.reply(403, json.dumps({"error": "path escapes root"}))
            return
        if not os.path.isfile(rp):
            self.reply(404, json.dumps({"error": "file not found (disk detached?)"})
                       , "application/json; charset=utf-8")
            return
        e = ext_of(rp)
        if e in IMG_EXTS:
            ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                     "gif": "image/gif", "bmp": "image/bmp", "webp": "image/webp",
                     "tif": "image/tiff", "tiff": "image/tiff",
                     "heic": "image/heic", "heif": "image/heif"}[e]
        elif e in VID_EXTS:
            ctype = {"mp4": "video/mp4", "mov": "video/quicktime",
                     "avi": "video/x-msvideo", "mts": "video/mp2t",
                     "m2ts": "video/mp2t", "m4v": "video/x-m4v",
                     "3gp": "video/3gpp"}[e]
        else:
            ctype = "application/octet-stream"
        size = os.path.getsize(rp)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(rp, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except Exception:
                    return

# ---------------------------------------------------------------- page --

PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<title>mediaarchiver GUI</title>
<style>
:root{--bg:#14161a;--panel:#1d2026;--line:#2a2e36;--tx:#d7dae0;--dim:#8a8f99;--acc:#4da3ff;--ok:#39c26d;--warn:#e0b34d;--err:#ff8f8f}
*{box-sizing:border-box}
body{margin:0;font:14px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--tx)}
header{display:flex;gap:14px;align-items:center;padding:10px 18px;background:var(--panel);border-bottom:1px solid var(--line)}
header h1{font-size:15px;margin:0;color:var(--acc)}
header .v{color:var(--dim);font-size:12px}
nav{display:flex;gap:4px;padding:8px 18px 0}
nav button{background:none;border:1px solid var(--line);border-bottom:none;color:var(--dim);padding:7px 16px;border-radius:8px 8px 0 0;cursor:pointer;font-size:13px}
nav button.on{color:var(--tx);background:var(--panel);border-color:var(--line)}
main{padding:16px 18px}
.hidden{display:none}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:14px}
.hint{font-size:12px;color:var(--dim);margin:2px 0 8px}
label{display:block;font-size:12px;color:var(--dim);margin:8px 0 2px}
input,select{width:100%;max-width:520px;background:#101216;color:var(--tx);border:1px solid var(--line);border-radius:6px;padding:6px 8px;font-size:13px}
.pathrow{display:flex;gap:6px;align-items:center;margin-top:2px}
.pathrow input{flex:1;max-width:520px;margin:0}
button.pick{flex:none;width:26px;height:26px;background:#262b33;color:var(--tx);border:1px solid var(--line);border-radius:6px;cursor:pointer;font-size:12px;line-height:1;padding:0}
.row{display:flex;gap:12px;flex-wrap:wrap}
.row>div{flex:1;min-width:220px}
button.act{background:var(--acc);color:#08121d;border:none;border-radius:6px;padding:8px 18px;font-size:14px;cursor:pointer;margin-top:12px;font-weight:600}
button.small{background:#262b33;color:var(--tx);border:1px solid var(--line);border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer;margin-top:10px;margin-right:6px}
#out{background:#0b0d10;border:1px solid var(--line);border-radius:8px;padding:10px;font:12px/1.4 ui-monospace,monospace;white-space:pre-wrap;max-height:340px;overflow-y:auto;color:#b9e3c9}
#out.err{color:var(--err)}
table{width:100%;border-collapse:collapse;font-size:12px}
th{position:sticky;top:0;background:var(--panel);text-align:left;color:var(--dim);font-weight:500;padding:6px 8px;border-bottom:1px solid var(--line)}
td{padding:5px 8px;border-bottom:1px solid #22262e;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
tr:hover td{background:#20242c;cursor:pointer}
.dim{color:var(--dim)}.ok{color:var(--ok)}.warn{color:var(--warn)}
#modal{position:fixed;inset:0;background:rgba(0,0,0,.8);display:none;align-items:center;justify-content:center;z-index:9}
#modal img,#modal video{max-width:94vw;max-height:90vh;border-radius:8px}
#picker{position:fixed;inset:0;background:rgba(0,0,0,.8);display:none;align-items:center;justify-content:center;z-index:8}
.pbox{background:var(--panel);border:1px solid var(--line);border-radius:10px;min-width:440px;max-width:80vw;max-height:80vh;display:flex;flex-direction:column;padding:12px}
.pbox .head{display:flex;gap:8px;align-items:center;margin-bottom:8px}
#plist{overflow-y:auto;min-height:140px;min-width:380px}
#plist div{padding:4px 8px;border-radius:4px;cursor:pointer}
#plist div:hover{background:#262b33}
#assistOut{background:#0b0d10;border:1px solid var(--line);border-radius:8px;padding:12px;white-space:pre-wrap;min-height:120px;max-height:320px;overflow-y:auto}
.proposal{background:#16202b;border:1px solid var(--acc);border-radius:8px;padding:10px;margin-top:10px}
#help{max-width:900px;line-height:1.6}
#help pre{background:#0b0d10;border:1px solid var(--line);border-radius:8px;padding:10px;overflow-x:auto}
#help code{background:#101216;border-radius:4px;padding:1px 5px}
#help a{color:var(--acc)}
#help h1,#help h2,#help h3{color:var(--acc);margin-top:20px}
#help .trow{font-family:ui-monospace,monospace;font-size:12px;color:var(--dim);margin:2px 0}
#toast{position:fixed;bottom:18px;right:18px;background:#20262e;border:1px solid var(--acc);border-radius:8px;padding:10px 16px;z-index:10;display:none;max-width:60vw}
.cfgcols{display:flex;gap:12px;flex-wrap:wrap;margin-top:8px}
.cfgcol{flex:1;min-width:210px;background:#101216;border:1px solid var(--line);border-radius:8px;padding:10px}
.cfgcol h4{margin:0 0 8px;font-size:13px;color:var(--acc)}
.cfgcol .exts{display:flex;flex-wrap:wrap;gap:4px}
.cfgcol .ext{display:inline-flex;align-items:center;gap:4px;background:#161a20;border:1px solid var(--line);border-radius:5px;padding:2px 8px;font-size:12px;cursor:pointer}
.cfgcol .ext input{width:auto;margin:0}
.cfgcol .addrow{display:flex;gap:6px;margin-top:10px}
.cfgcol .addrow input{flex:1;min-width:0;margin:0;text-transform:lowercase}
#cfgprev{background:#0b0d10;border:1px solid var(--line);border-radius:8px;padding:10px;font:12px/1.4 ui-monospace,monospace;white-space:pre-wrap;max-height:220px;overflow-y:auto;margin-top:10px}
h3{font-size:13px;color:var(--dim);font-weight:500;margin:0 0 6px;text-transform:uppercase;letter-spacing:.05em}
</style></head><body>
<header><h1>mediaarchiver GUI</h1><span class="v" id="ver"></span><span class="v" id="plat"></span>
<a href="https://github.com/Asgeirs-com/Windows-media-archiver" target="_blank" style="margin-left:auto;color:var(--acc);font-size:12px;text-decoration:none">repo on GitHub</a></header>
<nav><button id="tab-run" class="on">Run</button><button id="tab-browse">Browse</button><button id="tab-assist">Assist</button><button id="tab-settings">Settings</button><button id="tab-help">Help</button></nav>
<main>

<section id="sec-run">
 <div class="panel"><h3>Scan a disk (enumerate, metadata only)</h3>
  <div class="hint">Metadata only - no file is read. On Windows this runs diskindexer.exe; on Linux/macOS it runs localindex.py (the same scanner for non-NTFS disks, runbook section 7). Resolve later, with all disks attached.</div>
  <div class="row">
  <div><label>Disk root (or mounted disk path)</label><input id="s-root" class="path"></div>
  <div><label>Manifests out dir</label><input id="s-out" class="path"></div>
  <div><label>Label (disk identity, e.g. D-4A1B2C3D)</label><input id="s-label"></div>
  <div><label>Config (optional)</label><input id="s-cfg"></div>
  <div><label>State file (localindex, dedups vs archive)</label><input id="s-state" class="path"></div>
  <div><label>Duplicates csv (localindex)</label><input id="s-dup" class="path"></div>
  <div><label>Threads (localindex)</label><input id="s-th" value="2" style="max-width:80px"></div>
 </div><button class="act" onclick="run('scan',{root:v('s-root'),outdir:v('s-out'),label:v('s-label'),cfg:v('s-cfg'),state:v('s-state'),duplicates:v('s-dup'),threads:v('s-th')})">Run scan</button></div>

 <div class="panel"><h3>Resolve (global dedup + gold harvest)</h3>
  <div class="hint">ALL disks must be attached. Full stage 3 = the gold harvest (sha + md5 + dHash + EXIF) and the rot hunt; --no-confirm skips it (runbook section 4).</div>
  <div class="row"><div><label>Manifests dir</label><input id="r-dir" class="path"></div></div>
  <label style="margin-top:14px"><input type="checkbox" id="r-nc"> --no-confirm (skip stage 3)</label>
 <button class="act" onclick="run('resolve',{manifests:v('r-dir'),no_confirm:el('r-nc').checked})">Run resolve</button></div>

 <div class="panel"><h3>Pull (verified copy to archive)</h3>
  <div class="hint">Dedup-aware, hash-verified copy from the manifests' sources to the archive. Sources are read-only (runbook section 1).</div>
  <div class="row">
  <div><label>Manifest glob</label><input id="pl-glob" value="manifest-*.jsonl"></div>
  <div><label>Source root</label><input id="pl-src" class="path"></div>
  <div><label>Destination</label><input id="pl-dst" class="path"></div>
  <div><label>State file</label><input id="pl-state" value="state/copied.jsonl" class="path"></div>
 </div><label><input type="checkbox" id="pl-au"> --allow-unconfirmed (understood risk)</label>
 <button class="act" onclick="run('pull',{manifest_glob:v('pl-glob'),src_root:v('pl-src'),dest:v('pl-dst'),state:v('pl-state'),allow_unconfirmed:el('pl-au').checked})">Run pull</button></div>

 <div class="panel"><h3>Finalize (metadata + index.db)</h3>
  <div class="hint">Runs exiftool/ffprobe over the archive, reorganizes by EXIF date, builds the SQLite index (runbook section 6).</div>
  <div class="row">
  <div><label>Destination</label><input id="f-dst" class="path"></div>
  <div><label>State file</label><input id="f-state" class="path"></div>
  <div><label>DB</label><input id="f-db" value="index.db" class="path"></div>
  <div><label>Config</label><input id="f-cfg" value="mediatypes.cfg" class="path"></div>
 </div><button class="act" onclick="run('finalize',{dest:v('f-dst'),state:v('f-state'),db:v('f-db'),cfg:v('f-cfg')})">Run finalize</button></div>

 <div class="panel"><h3>cloudsync (dedup upload prep)</h3>
  <div class="hint">Prepares a deduplicated upload list; rclone does the verified transfer. Each machine authenticates rclone itself - never copy rclone.conf (runbook section 11). Add --trash-remote to honor the delete list (section 12).</div>
  <div class="row">
  <div><label>Remote</label><input id="c-remote" list="remotes" value="jotta:MediaArchive"></div>
  <div><label>Source (path:cloud-subpath)</label><input id="c-source" class="path"></div>
  <div><label>Out dir</label><input id="c-out" class="path"></div>
  <div><label>Config</label><input id="c-cfg" value="mediatypes.cfg"></div>
  <div><label>MD5 registry (--md5-remote)</label><input id="c-md5r" list="remotes" value="jotta:MediaArchive/.md5-registry"></div>
  <div><label>Trash (--trash-remote)</label><input id="c-trash" list="remotes"></div>
  <div><label>Local MD5 set (--md5-file, optional)</label><input id="c-md5f" class="path"></div>
  <div><label>Dedup vs other remote (--dedup-remote, optional)</label><input id="c-dedup" list="remotes"></div>
  <div><label>Threads</label><input id="c-th" value="4" style="max-width:80px"></div>
 </div>
 <datalist id="remotes"></datalist>
 <button class="small" onclick="refreshRemotes()">Refresh rclone remotes</button>
 <button class="act" onclick="run('cloudsync',{remote:v('c-remote'),source:v('c-source'),out:v('c-out'),cfg:v('c-cfg'),md5_remote:v('c-md5r'),trash_remote:v('c-trash'),md5_file:v('c-md5f'),dedup_remote:v('c-dedup'),threads:v('c-th')})">Run cloudsync</button></div>

 <div class="panel"><h3>Output</h3><div id="out">idle</div></div>
</section>

<section id="sec-browse" class="hidden">
 <div class="panel"><h3>Browse the manifests</h3>
  <div class="hint">The manifests are the inventory written by scan/resolve: one record per media file, with hashes and (after the 1.8 harvest) capture date, camera and metadata census. Pick the manifests dir, load the disks, then filter.
  Filters: <b>sha</b> = content-confirmed; <b>exif</b> = has a capture date; <b>no-exif</b> = scanned with NO capture date (a non-family SUSPECT signal - downloads, screenshots, re-encodes; never a verdict: scans and editors strip EXIF too); <b>phash</b> = perceptual key computed; <b>xmp</b> = deliberately edited/curated (a KEEP signal).
  Click a photo row to preview it from its source disk - the disk must be attached on THIS machine.</div>
  <div class="row">
  <div><label>Manifests dir</label><input id="b-dir" class="path"></div>
 </div><button class="small" onclick="loadManifests()">Load disks</button>
 <div id="disks" style="margin-top:10px"></div></div>
 <div class="panel"><div class="row">
  <div><label>Disk</label><select id="b-disk" style="max-width:260px"></select></div>
  <div><label>Stage</label><select id="b-stage" style="max-width:160px"></select></div>
  <div><label>Name contains</label><input id="b-q"></div>
  <div style="min-width:200px"><label>Has</label>
   <label style="display:inline"><input type="checkbox" value="sha"> sha</label>
   <label style="display:inline"><input type="checkbox" value="exif"> exif</label>
   <label style="display:inline"><input type="checkbox" value="noexif"> no-exif</label>
   <label style="display:inline"><input type="checkbox" value="phash"> phash</label>
   <label style="display:inline"><input type="checkbox" value="xmp"> xmp</label>
  </div>
 </div><button class="small" onclick="loadRecords()">Search records</button></div>
 <div class="panel" style="max-height:60vh;overflow:auto"><div id="rinfo" class="dim"></div>
 <table><thead><tr id="th"></tr></thead><tbody id="tbody"></tbody></table></div>
</section>

<section id="sec-assist" class="hidden">
 <div class="panel"><h3>AI assistant (it proposes; you confirm and press Run)</h3>
 <div class="row"><div><label>What do you want to do?</label><input id="a-q" placeholder="e.g. prepare a cloudsync run for the Seagate inbox"></div></div>
 <button class="small" onclick="askAssist()">Ask</button>
 <div id="assistOut" class="dim">With MISTRAL_API_KEY set, I propose the exact pipeline invocation for you to review; without it, I show local help. Type a question and press Ask.</div>
 <div id="proposal"></div></div>
</section>

<section id="sec-settings" class="hidden">
 <div class="panel"><h3>Tool paths (auto-detected from the repo layout, saved locally)</h3>
  <div class="hint">diskindexer.exe is Windows-only (NTFS); on Linux/macOS the scan button uses localindex.py instead (decision 23). The rclone binary path is passed to cloudsync via --rclone.</div>
  <div class="row">
  <div><label>diskindexer.exe (Windows)</label><input id="p-di" class="path"></div>
  <div><label>localindex.py (Linux/macOS)</label><input id="p-li" class="path"></div>
  <div><label>diskpuller.py</label><input id="p-dp" class="path"></div>
  <div><label>cloudsync.py</label><input id="p-cs" class="path"></div>
  <div><label>rclone binary</label><input id="p-rc" class="path"></div>
  <div><label>Config file (checksum below)</label><input id="p-cfgv" class="path"></div>
 </div><button class="small" onclick="savePaths()">Save paths</button>
 <button class="small" onclick="refreshRemotes()">Check rclone remotes (auth test)</button>
 <span id="cfgsha" class="dim"></span></div>

 <div class="panel"><h3>Result data (used by packaging)</h3><div class="row">
  <div><label>Manifests dir</label><input id="set-manifests" class="path"></div>
  <div><label>State file (copied.jsonl)</label><input id="set-state" class="path"></div>
  <div><label>Index db (index.db)</label><input id="set-db" class="path"></div>
 </div><button class="small" onclick="saveDataPaths()">Save data paths</button></div>

 <div class="panel"><h3>Package to a backup disk</h3>
  <p class="hint">Copies software (the whole repo, docs included), manifests, state and index into one folder, so a disk moved between computers carries everything needed to continue. A README explains the restore.</p>
  <div class="row"><div><label>Destination folder on the backup disk</label><input id="set-dest" class="path"></div></div>
  <button class="act" onclick="run('package',{dest:v('set-dest')})">Package now</button>
  <span class="dim">Progress shows in the Run tab output console.</span></div>

 <div class="panel"><h3>Stage setup (mediatypes.cfg)</h3>
  <div class="hint">Tick the file types to index per stage. The config file is WRITTEN by Save - a .bak backup of the old one is kept next to it. Keep the file identical on every machine (the checksum above verifies it).</div>
  <div class="cfgcols" id="cfgcols"></div>
  <div id="cfgprev"></div>
  <button class="small" onclick="loadCfg()">Reload from file</button>
  <button class="small" onclick="saveCfg()">Save config</button></div>
</section>

<section id="sec-help" class="hidden">
 <div class="panel"><h3>Runbook (rendered from RUNBOOK.md in the repo)</h3>
 <div id="help" class="dim">loading...</div></div>
</section>
</main>
<div id="modal" onclick="this.style.display='none'"></div>
<div id="picker" style="display:none"><div class="pbox" onclick="event.stopPropagation()"><div class="head"><b>Choose a folder</b><span id="pcur" class="dim" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"></span>
<button class="small" style="margin:0" onclick="fsUp()">Up</button>
<button class="small" style="margin:0" onclick="fsChoose()">Choose</button>
<button class="small" style="margin:0" onclick="pickerClose()">Cancel</button></div><div id="plist"></div></div></div>
<div id="toast"></div>
<script>
const $=id=>document.getElementById(id);
const el=$;const v=id=>$(id).value.trim();
function say(msg,err){const t=$('toast');t.textContent=msg;t.style.borderColor=err?'#ff8f8f':'#4da3ff';t.style.display='block';clearTimeout(t._t);t._t=setTimeout(()=>t.style.display='none',4000);}
function tab(n){['run','browse','assist','settings','help'].forEach(k=>{$('tab-'+k).className=k===n?'on':'';$('sec-'+k).className=k===n?'':'hidden'});
 if(n==='browse'&&$('b-dir').value)loadManifests();
 if(n==='help')loadHelp();
 if(n==='settings'&&!$('cfgcols').dataset.done)loadCfg();}
['run','browse','assist','settings','help'].forEach(k=>$('tab-'+k).onclick=()=>tab(k));
let last=0,timer=null;
function poll(){fetch('/api/output?since='+last).then(r=>r.json()).then(o=>{last=o.last;
 const out=$('out');if(o.lines.length){if(out.textContent==='idle')out.textContent='';
  o.lines.forEach(l=>out.textContent+=l[1]+'\n');out.scrollTop=out.scrollHeight;}
 if(o.running===false&&o.exit_code!==null){out.className=o.exit_code===0?'':'err';say(o.exit_code===0?'run finished OK (exit 0)':'run FAILED (exit '+o.exit_code+')',o.exit_code!==0);}
 if(o.running)timer=setTimeout(poll,900);else{clearTimeout(timer);timer=null;}});}
async function run(tool,args){if(timer){say('a run is already active',true);return;}
 const r=await fetch('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tool,args})});
 const o=await r.json();if(!o.ok){say(o.error||o.msg,true);return}
 say('started');const out=$('out');out.textContent='';out.className='';last=0;tab('run');poll();}
async function savePaths(){await fetch('/api/state',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({'diskindexer':v('p-di'),'localindex':v('p-li'),'diskpuller':v('p-dp'),'cloudsync':v('p-cs'),'rclone':v('p-rc'),'cfg':v('p-cfgv')})});await showCfg();say('paths saved');}
async function saveDataPaths(){await fetch('/api/state',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({'manifests_dir':v('set-manifests'),'state_file':v('set-state'),'db_path':v('set-db')})});say('data paths saved');}
async function showCfg(){const s=await(await fetch('/api/state')).json();$('p-cfgv').value=s.saved.cfg||'';$('cfgsha').textContent=s.cfg_sha256?('cfg sha256: '+s.cfg_sha256.slice(0,16)+'... (compare across machines)'):'cfg checksum: (set a config file to verify)';}
async function refreshRemotes(){const s=await(await fetch('/api/remotes')).json();
 const dl=$('remotes');dl.innerHTML='';
 (s.remotes||[]).forEach(r=>{const op=document.createElement('option');op.value=r;dl.appendChild(op);});
 say(s.error?('rclone: '+s.error):((s.remotes||[]).length+' remotes found - they now autocomplete in cloudsync fields'),!!s.error);}
async function init(){const s=await(await fetch('/api/state')).json();$('ver').textContent='v'+s.version.split(' ')[0];
 $('plat').textContent='('+s.platform+')';
 $('p-di').value=s.saved.diskindexer||'';$('p-li').value=s.saved.localindex||'';$('p-dp').value=s.saved.diskpuller||'';$('p-cs').value=s.saved.cloudsync||'';
 $('p-rc').value=s.saved.rclone||'rclone';
 $('p-cfgv').value=s.saved.cfg||'';if(s.cfg_sha256)$('cfgsha').textContent='cfg sha256: '+s.cfg_sha256.slice(0,16)+'...';
 $('set-manifests').value=s.saved.manifests_dir||'';$('set-state').value=s.saved.state_file||'';$('set-db').value=s.saved.db_path||'';
 document.querySelectorAll('input.path').forEach(inp=>{const w=document.createElement('div');w.className='pathrow';
  const b=document.createElement('button');b.className='pick';b.textContent='...';b.title='pick a folder';
  b.onclick=e=>{e.preventDefault();pickOpen(inp.id);};
  inp.replaceWith(w);w.appendChild(b);w.appendChild(inp);});
 if(s.platform==='win32'){['s-state','s-dup','s-th'].forEach(id=>{const e=$(id);if(e)e.parentElement.style.display='none';});}}
let DISKS=[];
async function loadManifests(){const d=v('b-dir');if(!d){say('enter or pick a manifests folder first',true);return;}
 const o=await(await fetch('/api/manifests?dir='+encodeURIComponent(d))).json();
 if(o.error){say(o.error,true);$('disks').textContent=o.error;return;}
 DISKS=o.disks;const dd=$('b-disk');dd.innerHTML='<option value="">(all)</option>';
 const ss=$('b-stage');const stages=new Set();o.disks.forEach(x=>{const op=document.createElement('option');op.value=x.label;op.textContent=x.label+' ('+x.files+' files, '+x.root+')';dd.appendChild(op);Object.keys(x.stages).forEach(s=>stages.add(s));});
 ss.innerHTML='<option value="">(all)</option>';[...stages].sort().forEach(s=>{const op=document.createElement('option');op.value=s;op.textContent=s;ss.appendChild(op);});
 $('disks').innerHTML=o.disks.length?'':'<span class="dim">no manifests found in that directory</span>';
 say(o.disks.length?o.disks.length+' disk(s) loaded':'no manifests found',!o.disks.length);
 loadRecords();}
async function loadRecords(){const d=v('b-dir');if(!d){say('enter or pick a manifests folder first',true);return;}
 const has=[...document.querySelectorAll('#sec-browse input[type=checkbox]:checked')].map(c=>c.value).join(',');
 const q='/api/records?dir='+encodeURIComponent(d)+'&disk='+encodeURIComponent($('b-disk').value)+'&stage='+encodeURIComponent($('b-stage').value)+'&q='+encodeURIComponent(v('b-q'))+'&has='+has;
 const o=await(await fetch(q)).json();
 $('rinfo').textContent=o.total+' match(es), showing '+o.rows.length;
 const cols=['path','stage','size','exif_date','make','model','blocks','sha256','phash','err'];
 $('th').innerHTML=cols.map(c=>'<th>'+c+'</th>').join('');
 const tb=$('tbody');tb.innerHTML='';
 o.rows.forEach(r=>{const tr=document.createElement('tr');
  tr.innerHTML=cols.map(c=>{let x=r[c];if(c==='size')x=x==null?'':fmtSize(x);if(x==null)x='<span class="dim">-</span>';return '<td>'+x+'</td>'}).join('');
  const e=r.ext||'';const media=['jpg','jpeg','png','gif','bmp','webp','tif','tiff','mp4','mov','avi','mts','m2ts','heic'].includes(e);
  if(media)tr.onclick=()=>{const m=$('modal');
   const url='/raw?root='+encodeURIComponent(r.root)+'&path='+encodeURIComponent(r.path);
   m.innerHTML=e==='mp4'||e==='mov'||e==='avi'||e==='mts'||e==='m2ts'?'<video controls autoplay src="'+url+'"></video>':'<img src="'+url+'">';
   m.style.display='flex';};
  tb.appendChild(tr);});}
function fmtSize(n){return n>1e9?(n/1e9).toFixed(1)+'G':n>1e6?(n/1e6).toFixed(1)+'M':n>1e3?(n/1e3).toFixed(0)+'k':n}
async function askAssist(){const p=v('a-q');if(!p){say('type a question first',true);return;}
 $('assistOut').textContent='... thinking ...';$('proposal').innerHTML='';
 const o=await(await fetch('/api/assist',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({prompt:p,history:[]})})).json();
 $('assistOut').textContent=o.reply||('(no reply)');
 const pr=$('proposal');
 if(o.proposal&&o.proposal.tool){const box=document.createElement('div');box.className='proposal';
  const pre=document.createElement('pre');pre.textContent=JSON.stringify(o.proposal,null,1);box.appendChild(pre);
  const btn=document.createElement('button');btn.className='act';btn.style.margin='0';btn.textContent='Fill form for review';
  btn.onclick=()=>fillProposal(o.proposal);box.appendChild(btn);pr.appendChild(box);}
 else pr.innerHTML='';}
function fillProposal(p){const a=p.args||{};
 if(p.tool==='scan'){tab('run');$('s-root').value=a.root||'';$('s-out').value=a.outdir||'';$('s-label').value=a.label||'';$('s-cfg').value=a.cfg||'';}
 if(p.tool==='resolve'){tab('run');$('r-dir').value=a.manifests||'';$('r-nc').checked=!!a.no_confirm;}
 if(p.tool==='pull'){tab('run');$('pl-glob').value=a.manifest_glob||'';$('pl-src').value=a.src_root||'';$('pl-dst').value=a.dest||'';$('pl-state').value=a.state||'';$('pl-au').checked=!!a.allow_unconfirmed;}
 if(p.tool==='finalize'){tab('run');$('f-dst').value=a.dest||'';$('f-state').value=a.state||'';$('f-db').value=a.db||'';$('f-cfg').value=a.cfg||'';}
 if(p.tool==='cloudsync'){tab('run');$('c-remote').value=a.remote||'';$('c-source').value=a.source||'';$('c-out').value=a.out||'';$('c-cfg').value=a.cfg||'';$('c-md5r').value=a.md5_remote||'';$('c-trash').value=a.trash_remote||'';$('c-md5f').value=a.md5_file||'';$('c-dedup').value=a.dedup_remote||'';$('c-th').value=a.threads||4;}
 say('proposal loaded - review the fields, then press the tool Run button');}
async function loadHelp(){if($('help').dataset.done)return;const h=await(await fetch('/api/runbook')).text();$('help').innerHTML=h;$('help').className='';$('help').dataset.done=1;}
// ---- visual config editor ----
const CFG_HEAD="; mediatypes.cfg - generated by mediaarchiver-gui\n; tool = exif | video | none; extensions: space-separated, no leading dot.\n; Keep IDENTICAL on every machine that scrapes or pulls.\n\n";
const CFG_STAGES=[
 {key:"photos",title:"Images",tool:"exif",
  universe:["jpg","jpeg","jfif","heic","heif","avif","arw","dng","nef","cr2","crw","orf","rw2","raf","sr2","pef","tif","tiff","bmp","png","gif","webp"]},
 {key:"clips",title:"Videos",tool:"video",
  universe:["mov","avi","mp4","m4v","3gp","mpg","mpeg","mts","m2ts","mod","tod","dv","wmv","mkv","webm","flv","vob"]},
 {key:"archives",title:"Others (archives)",tool:"none",
  universe:["zip","rar","7z","tar","gz","bz2","xz","iso"]}];
let CFG_SETS={photos:new Set(),clips:new Set(),archives:new Set()};
function parseCfg(text){CFG_SETS={photos:new Set(),clips:new Set(),archives:new Set()};
 let cur=null;text.split('\n').forEach(line=>{line=line.split(';')[0];
  const m=line.match(/^\s*\[(\w+)\]/);if(m){cur=m[1].toLowerCase();return;}
  const e=line.match(/^\s*extensions\s*=\s*(.*)/);
  if(e&&cur&&CFG_SETS[cur]!==undefined)e[1].trim().split(/\s+/).filter(Boolean).forEach(x=>CFG_SETS[cur].add(x.toLowerCase()));});}
function genCfgText(){let t=CFG_HEAD;
 CFG_STAGES.forEach(st=>{const exts=[...CFG_SETS[st.key]].sort();if(!exts.length)return;
  t+="["+st.key+"]\ntool = "+st.tool+"\nextensions = "+exts.join(" ")+"\n\n";});return t;}
function renderCfg(){const cols=$('cfgcols');cols.innerHTML='';
 CFG_STAGES.forEach(st=>{const col=document.createElement('div');col.className='cfgcol';
  const h=document.createElement('h4');h.textContent=st.title+' - tool: '+st.tool;col.appendChild(h);
  const wrap=document.createElement('div');wrap.className='exts';
  const all=[...new Set([...st.universe,...CFG_SETS[st.key]])].sort();
  all.forEach(xt=>{const lb=document.createElement('label');lb.className='ext';
   const cb=document.createElement('input');cb.type='checkbox';cb.checked=CFG_SETS[st.key].has(xt);
   cb.onchange=()=>{if(cb.checked)CFG_SETS[st.key].add(xt);else CFG_SETS[st.key].delete(xt);renderPrev();};
   lb.appendChild(cb);lb.appendChild(document.createTextNode(xt));wrap.appendChild(lb);});
  col.appendChild(wrap);
  const add=document.createElement('div');add.className='addrow';
  const inp=document.createElement('input');inp.placeholder='add new type...';
  const btn=document.createElement('button');btn.className='pick';btn.textContent='+';
  btn.onclick=()=>{const nv=inp.value.trim().toLowerCase().replace(/^\./,'');
   if(!nv){say('type a file extension first',true);return}
   CFG_SETS[st.key].add(nv);renderCfg();renderPrev();say('added '+nv+' to '+st.title);};
  add.appendChild(inp);add.appendChild(btn);col.appendChild(add);
  cols.appendChild(col);});
 renderPrev();}
function renderPrev(){$('cfgprev').textContent=genCfgText();}
async function loadCfg(){$('cfgcols').dataset.done=1;
 const s=await(await fetch('/api/cfg-content')).json();
 if(s.error){$('cfgprev').textContent=s.error;say(s.error,true);return}
 parseCfg(s.content);renderCfg();say('config loaded - tick the file types you want');}
async function saveCfg(){const r=await fetch('/api/cfg-content',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({content:genCfgText()})});
 const o=await r.json();say(o.error||('config saved'+(o.bak?' (backup: '+o.bak+')':'')),!!o.error);if(!o.error)await showCfg();}
// ---- folder picker (on-demand overlay; browser sandbox forbids native OS dialogs) ----
let pickTarget=null,fsCur='';
function pickerClose(){$('picker').style.display='none';}
function pickOpen(target){pickTarget=target;
 const cur=$(target).value.trim();fsCur=cur&&cur.indexOf('/')>=0||cur.indexOf('\\')>=0?cur:'';
 $('picker').style.display='flex';fsGo(fsCur);}
async function fsGo(dir){const o=await(await fetch('/api/fs?dir='+encodeURIComponent(dir))).json();
 fsCur=o.dir||'';fsRender(o);}
function fsRender(o){$('pcur').textContent=o.dir||'(home / drives)';
 $('pcur').dataset.parent=o.parent||'';
 const l=$('plist');l.innerHTML='';
 (o.entries||[]).forEach(name=>{const d=document.createElement('div');d.textContent=name;
  d.ondblclick=d.onclick=()=>fsGo(fsCur?fsCur.replace(/[\/\\]?$/,'')+sep()+name:name);l.appendChild(d);});
 if(!o.entries||!o.entries.length){const d=document.createElement('div');d.className='dim';d.textContent=o.error||'(no subfolders)';l.appendChild(d);}}
function sep(){return fsCur.indexOf('\\')>=0?'\\':'/';}
function fsUp(){const p=$('pcur').dataset.parent;if(p)fsGo(p);else fsGo('');}
function fsChoose(){if(!pickTarget){pickerClose();return}
 $(pickTarget).value=fsCur||'';pickerClose();say('folder chosen: '+fsCur);}
init();
</script></body></html>
"""


# ------------------------------------------------------------------ main --

def main():
    port = DEFAULT_PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("mediaarchiver-gui %s" % VERSION)
    print("Open http://127.0.0.1:%d  (Ctrl+C to stop; loopback only)" % port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")

if __name__ == "__main__":
    main()
