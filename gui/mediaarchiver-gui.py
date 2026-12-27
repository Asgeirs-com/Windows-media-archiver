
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

VERSION = "3.0 (2026-12-28)"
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

DEFAULT_CFG_TEXT = ("; mediatypes.cfg - mediaarchiver workspace default\n"
    "; tool = exif | video | none; extensions: space-separated, no leading dot.\n\n"
    "[photos]\ntool = exif\nextensions = jpg jpeg heic heif arw\n\n"
    "[clips]\ntool = video\nextensions = mov avi mp4 m4v mpg mpeg mts m2ts 3gp wmv dv mod tod\n\n"
    ";[archives]\n;tool = none\n;extensions = zip rar 7z\n")

def ws_path():
    return SAVED.get("workspace", "")

def ws_load():
    if not ws_path():
        return {}
    p = os.path.join(ws_path(), "workspace.json")
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def ws_derived():
    w = ws_path()
    if not w:
        return {}
    cfg = ws_load()
    return {
        "root": w,
        "manifests": os.path.join(w, "manifests"),
        "state": os.path.join(w, "state", "copied.jsonl"),
        "db": os.path.join(w, "index", "index.db"),
        "cfg": os.path.join(w, "config", "mediatypes.cfg"),
        "reports": os.path.join(w, "reports"),
        "archive": cfg.get("archive") or os.path.join(w, "archive"),
        "remote": cfg.get("remote", ""),
        "md5_remote": cfg.get("md5_remote", ""),
        "trash_remote": cfg.get("trash_remote", ""),
    }

def ws_status():
    d = ws_derived()
    if not d:
        return None
    man_files = resume_files = 0
    labels = []
    if os.path.isdir(d["manifests"]):
        for fn in os.listdir(d["manifests"]):
            if fn.startswith("manifest-") and fn.endswith(".jsonl"):
                man_files += 1
                lab = fn[len("manifest-"):-len("-photos.jsonl")] if fn.endswith("-photos.jsonl") else None
                if lab:
                    labels.append(lab)
            elif fn.startswith("resume-"):
                resume_files += 1
    state_rows = 0
    try:
        if os.path.isfile(d["state"]):
            with open(d["state"], encoding="utf-8") as f:
                state_rows = sum(1 for line in f if line.strip())
    except Exception:
        pass
    reports_ok = False
    try:
        if os.path.isdir(d["reports"]):
            reports_ok = any(fn.startswith("upload-") for fn in os.listdir(d["reports"]))
    except Exception:
        pass
    steps = {
        "scan": man_files > 0,
        "resolve": resume_files > 0,
        "pull": state_rows > 0,
        "finalize": os.path.isfile(d["db"]),
        "cloud": reports_ok,
    }
    return {"derived": d, "steps": steps, "manifest_files": man_files,
            "state_rows": state_rows, "labels": sorted(set(labels))}

def ws_create(path, archive=None, remote=""):
    for sub in ("manifests", "state", "index", "reports", "config"):
        os.makedirs(os.path.join(path, sub), exist_ok=True)
    cfgp = os.path.join(path, "config", "mediatypes.cfg")
    if not os.path.isfile(cfgp):
        src = SAVED.get("cfg", "")
        content = ""
        if src and os.path.isfile(src):
            try:
                with open(src, encoding="utf-8") as f:
                    content = f.read()
            except Exception:
                content = ""
        if not content.strip():
            content = DEFAULT_CFG_TEXT
        with open(cfgp, "w", encoding="utf-8") as f:
            f.write(content)
    ws = {"version": 1, "archive": archive or os.path.join(path, "archive"),
          "remote": remote or "jotta:MediaArchive"}
    with open(os.path.join(path, "workspace.json"), "w", encoding="utf-8") as f:
        json.dump(ws, f, indent=1)
    return ws

def ws_open(path):
    SAVED["workspace"] = path
    rec = SAVED.get("recent_workspaces", [])
    if path in rec:
        rec.remove(path)
    rec.insert(0, path)
    SAVED["recent_workspaces"] = rec[:5]
    d = ws_derived()
    if d:
        SAVED["cfg"] = d["cfg"]      # the visual editor edits the WORKSPACE config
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
    if dest == ws_path():
        # self-containment: the workspace becomes the portable bundle
        soft = os.path.join(dest, "software")
        if os.path.isdir(soft):
            shutil.rmtree(soft)
        run_lines("copying the repo -> workspace software/ ...")
        shutil.copytree(repo, soft, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
        with open(os.path.join(dest, "README.txt"), "w", encoding="utf-8") as f:
            f.write(PACKAGE_README)
        run_lines("README.txt written")
        run_lines("WORKSPACE IS SELF-CONTAINED -> " + dest)
        return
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
    """Server-side assembly from whitelisted tools. Never trust client strings.
    Workspace conventions fill every gap: nothing is configured twice."""
    s = SAVED
    d = ws_derived()
    di = s.get("diskindexer", "diskindexer.exe")
    dp = s.get("diskpuller", "diskpuller.py")
    cs = s.get("cloudsync", "cloudsync.py")
    if tool == "scan":
        if sys.platform == "win32":
            c = [di, a.get("root", ""), a.get("outdir", "") or (d and d["manifests"] or "")]
            if a.get("label"):
                c.append(a["label"])
            c.append(a.get("cfg", "") or (d and d["cfg"] or ""))
            return c, a.get("outdir")
        # Linux/macOS: localindex.py is the scanner (decision 23)
        li = s.get("localindex", "localindex.py")
        try:
            threads = max(1, min(16, int(a.get("threads", 2))))
        except Exception:
            threads = 2
        c = [sys.executable, li, "--root", a.get("root", ""),
             "--out", a.get("outdir", "") or (d and d["manifests"] or ""),
             "--threads", str(threads)]
        if a.get("label"):
            c += ["--label", a["label"]]
        c += ["--state", a.get("state", "") or (d and d["state"] or "")]
        c += ["--cfg", a.get("cfg", "") or (d and d["cfg"] or "")]
        if a.get("duplicates"):
            c += ["--duplicates", a["duplicates"]]
        return c, a.get("outdir")
    if tool == "resolve":
        if sys.platform != "win32":
            raise ValueError("resolve is the Windows diskindexer's global pass; on this "
                             "machine each disk is scanned with localindex, which hashes "
                             "and dedups inline - no separate resolve step is needed")
        c = [di, "--resolve", a.get("manifests", "") or (d and d["manifests"] or "")]
        if a.get("no_confirm"):
            c.append("--no-confirm")
        return c, None
    if tool == "pull":
        c = [sys.executable, dp, "pull", "--manifest", a.get("manifest_glob", "") or "manifest-*.jsonl",
             "--src-root", a.get("src_root", ""), "--dest", a.get("dest", "") or (d and d["archive"] or ""),
             "--state", a.get("state", "") or (d and d["state"] or "")]
        if a.get("allow_unconfirmed"):
            c.append("--allow-unconfirmed")
        return c, None
    if tool == "finalize":
        return [sys.executable, dp, "finalize", "--dest", a.get("dest", "") or (d and d["archive"] or ""),
                "--state", a.get("state", "") or (d and d["state"] or ""),
                "--db", a.get("db", "") or (d and d["db"] or ""),
                "--cfg", a.get("cfg", "") or (d and d["cfg"] or "mediatypes.cfg")], None
    if tool == "cloudsync":
        try:
            threads = max(1, min(16, int(a.get("threads", 4))))
        except Exception:
            threads = 4
        c = [sys.executable, cs, "--remote", a.get("remote", "") or (d and d["remote"] or ""),
             "--source", a.get("source", ""), "--out", a.get("out", "") or (d and d["reports"] or ""),
             "--cfg", a.get("cfg", "") or (d and d["cfg"] or "mediatypes.cfg"), "--threads", str(threads)]
        mr = a.get("md5_remote", "") or (d and d["md5_remote"] or "")
        if mr:
            c += ["--md5-remote", mr]
        tr = a.get("trash_remote", "") or (d and d["trash_remote"] or "")
        if tr:
            c += ["--trash-remote", tr]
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
        if u.path == "/api/workspace":
            st = ws_status()
            self.reply(200, json.dumps({
                "workspace": ws_path(),
                "recent": SAVED.get("recent_workspaces", []),
                "status": st}))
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
        if u.path == "/api/workspace":
            action = body.get("action", "open")
            if action == "save":
                if not ws_path():
                    self.reply(400, json.dumps({"error": "open a workspace first"}))
                    return
                ws = ws_load()
                ws["archive"] = body.get("archive", "") or ws.get("archive", "")
                ws["remote"] = body.get("remote", "") or ws.get("remote", "")
                ws["md5_remote"] = body.get("md5_remote", "")
                ws["trash_remote"] = body.get("trash_remote", "")
                with open(os.path.join(ws_path(), "workspace.json"), "w", encoding="utf-8") as f:
                    json.dump(ws, f, indent=1)
                self.reply(200, json.dumps({"ok": True, "status": ws_status()}))
                return
            path = (body.get("path") or "").strip()
            if not path:
                self.reply(400, json.dumps({"error": "choose a workspace folder first"}))
                return
            if action == "create":
                if os.path.exists(path) and os.listdir(path):
                    self.reply(400, json.dumps({"error": path + " is not empty (open it, or pick an empty folder)"}))
                    return
                try:
                    os.makedirs(path, exist_ok=True)
                    ws_create(path, body.get("archive", ""), body.get("remote", ""))
                except Exception as e:
                    self.reply(400, json.dumps({"error": str(e)}))
                    return
            elif not os.path.isfile(os.path.join(path, "workspace.json")):
                self.reply(400, json.dumps({"error": "not a workspace (no workspace.json): use Create"}))
                return
            ws_open(path)
            self.reply(200, json.dumps({"ok": True, "workspace": path, "status": ws_status()}))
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
<title>mediaarchiver</title>
<style>
:root{--bg:#14161a;--panel:#1d2026;--line:#2a2e36;--tx:#d7dae0;--dim:#8a8f99;--acc:#4da3ff;--ok:#39c26d;--warn:#e0b34d;--err:#ff8f8f}
*{box-sizing:border-box}
body{margin:0;font:14px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--tx)}
header{display:flex;gap:12px;align-items:center;padding:10px 18px;background:var(--panel);border-bottom:1px solid var(--line)}
header h1{font-size:15px;margin:0;color:var(--acc);cursor:pointer}
header .v{color:var(--dim);font-size:12px}
nav{display:flex;gap:4px;padding:8px 18px 0}
nav button{background:none;border:1px solid var(--line);border-bottom:none;color:var(--dim);padding:7px 16px;border-radius:8px 8px 0 0;cursor:pointer;font-size:13px}
nav button.on{color:var(--tx);background:var(--panel);border-color:var(--line)}
main{padding:16px 18px;max-width:1200px}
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
.step{display:flex;gap:14px;align-items:flex-start}
.stepnum{flex:none;width:34px;height:34px;border-radius:50%;background:#101216;border:1px solid var(--acc);color:var(--acc);font-weight:700;display:flex;align-items:center;justify-content:center;margin-top:4px}
.chip{display:inline-block;border-radius:10px;padding:1px 10px;font-size:11px;margin-left:8px;vertical-align:middle}
.chip.ok{background:#12351f;color:var(--ok)}
.chip.no{background:#22262e;color:var(--dim)}
#out{background:#0b0d10;border:1px solid var(--line);border-radius:8px;padding:10px;font:12px/1.4 ui-monospace,monospace;white-space:pre-wrap;max-height:300px;overflow-y:auto;color:#b9e3c9}
#out.err{color:var(--err)}
table{width:100%;border-collapse:collapse;font-size:12px}
th{position:sticky;top:0;background:var(--panel);text-align:left;color:var(--dim);font-weight:500;padding:6px 8px;border-bottom:1px solid var(--line)}
td{padding:5px 8px;border-bottom:1px solid #22262e;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
tr:hover td{background:#20242c;cursor:pointer}
.dim{color:var(--dim)}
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
.big{font-size:16px;color:var(--tx);margin:0 0 10px}
</style></head><body>
<header><h1 onclick="showStart()">mediaarchiver</h1><span class="v" id="ver"></span><span class="v" id="wsname"></span><span class="v" id="plat"></span>
<a href="https://github.com/Asgeirs-com/Windows-media-archiver" target="_blank" style="margin-left:auto;color:var(--acc);font-size:12px;text-decoration:none">repo on GitHub</a></header>
<nav><button id="tab-pipeline" class="on">Pipeline</button><button id="tab-browse">Browse</button><button id="tab-assist">Assist</button><button id="tab-settings">Settings</button><button id="tab-help">Help</button></nav>
<main>

<section id="sec-pipeline">
 <div class="panel" id="startcard">
  <h3>Start</h3>
  <p class="big">One folder holds everything: your media inventory, dedup state, index, reports and settings. Create it once - on this machine or on the big backup disk - and the whole pipeline follows.</p>
  <div class="row">
   <div><label>New workspace folder (empty)</label><input id="ws-new" class="path"></div>
   <div><label>Media archive folder (the big disk; default: inside the workspace)</label><input id="ws-archive" class="path"></div>
   <div><label>rclone remote (cloud)</label><input id="ws-remote" value="jotta:MediaArchive"></div>
  </div>
  <button class="act" onclick="createWS()">Create workspace</button>
  <div id="recents"></div>
  <div class="hint">Already have one? Open it below, or run: python3 mediaarchiver-gui.py --init /path/to/folder</div>
 </div>

 <div id="pipe" class="hidden">
 <div class="panel"><div class="step"><div class="stepnum">1</div><div style="flex:1">
  <h3>Scan disks <span class="chip no" id="chip-scan">not yet</span></h3>
  <div class="hint">Point at a disk (any OS - the right scanner is picked automatically: diskindexer.exe on Windows, localindex.py on Linux/macOS). Metadata only, nothing is read or copied yet. Repeat for each disk.</div>
  <div class="row">
   <div><label>Disk root</label><input id="st1-root" class="path"></div>
   <div><label>Label (optional)</label><input id="st1-label"></div>
  </div>
  <button class="act" onclick="run('scan',{root:v('st1-root'),label:v('st1-label')})">Scan this disk</button>
  <div class="hint" id="scanned-list"></div>
 </div></div></div>

 <div class="panel"><div class="step"><div class="stepnum">2</div><div style="flex:1">
  <h3>Deduplicate + harvest <span class="chip no" id="chip-resolve">not yet</span></h3>
  <div class="hint">With ALL disks attached: groups duplicates globally, confirms them with full hashes, hunts bitrot, and harvests dHash + EXIF capture dates. One button - everything else is derived.</div>
  <label><input type="checkbox" id="st2-nc"> quick mode: --no-confirm (skip the full-hash pass)</label>
  <button class="act" onclick="run('resolve',{no_confirm:el('st2-nc').checked})">Deduplicate</button>
 </div></div></div>

 <div class="panel"><div class="step"><div class="stepnum">3</div><div style="flex:1">
  <h3>Copy to the local archive <span class="chip no" id="chip-pull">not yet</span></h3>
  <div class="hint">Hash-verified, dedup-aware copy of the winners to the archive folder (change it in Settings). Sources are only ever read.</div>
  <div class="row"><div><label>Source root (the disks' parent / share root)</label><input id="st3-src" class="path"></div></div>
  <label><input type="checkbox" id="st3-au"> --allow-unconfirmed (understood risk)</label>
  <button class="act" onclick="run('pull',{src_root:v('st3-src'),allow_unconfirmed:el('st3-au').checked})">Copy to archive</button>
 </div></div></div>

 <div class="panel"><div class="step"><div class="stepnum">4</div><div style="flex:1">
  <h3>Finalize <span class="chip no" id="chip-finalize">not yet</span></h3>
  <div class="hint">EXIF-dates the archive tree, extracts metadata, builds the index database. Needs exiftool/ffprobe installed.</div>
  <button class="act" onclick="run('finalize',{})">Finalize</button>
 </div></div></div>

 <div class="panel"><div class="step"><div class="stepnum">5</div><div style="flex:1">
  <h3>Cloud backup <span class="chip no" id="chip-cloud">not yet</span></h3>
  <div class="hint">Prepares a deduplicated upload of a folder to the workspace's rclone remote, honoring the MD5 registry and the delete list. It prints the exact rclone command in the output below - review and run it when ready (needs rclone configured on THIS machine, runbook section 11).</div>
  <div class="row">
   <div><label>Folder to back up</label><input id="st5-src" class="path"></div>
   <div><label>Cloud subpath</label><input id="st5-sub"></div>
  </div>
  <button class="act" onclick="run('cloudsync',{source:v('st5-src')+':'+v('st5-sub')})">Prepare upload</button>
 </div></div></div>

 <div class="panel"><h3>Output</h3><div id="out">idle</div></div>
 </div>
</section>

<section id="sec-browse" class="hidden">
 <div class="panel"><h3>Browse the manifests</h3>
  <div class="hint">The manifests are the inventory written by scan/dedup: one record per media file, with hashes, capture date, camera and metadata census. Filters: <b>sha</b> = content-confirmed; <b>exif</b> = has a capture date; <b>no-exif</b> = NO capture date (non-family SUSPECT signal - never a verdict); <b>phash</b> = perceptual key; <b>xmp</b> = deliberately edited (KEEP signal). Click a photo row to preview it - the source disk must be attached here.</div>
  <div class="row">
  <div><label>Manifests dir (defaults to the workspace)</label><input id="b-dir" class="path"></div>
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
 <div id="assistOut" class="dim">With MISTRAL_API_KEY set, I propose the exact pipeline step for you to review; without it, I show local help. Type a question and press Ask.</div>
 <div id="proposal"></div></div>
</section>

<section id="sec-settings" class="hidden">
 <div class="panel"><h3>Workspace</h3>
  <div class="hint">These live in workspace.json INSIDE the workspace - copy the folder to another machine and everything travels with it.</div>
  <div class="row">
  <div><label>Workspace folder</label><input id="w-path" disabled></div>
  <div><label>Media archive folder (big disk)</label><input id="w-archive" class="path"></div>
  <div><label>rclone remote</label><input id="w-remote"></div>
  <div><label>MD5 registry path</label><input id="w-md5r"></div>
  <div><label>Trash remote (delete list)</label><input id="w-trash"></div>
 </div>
 <button class="small" onclick="saveWS()">Save workspace settings</button>
 <button class="small" onclick="showStart()">Switch / create workspace</button>
 <button class="small" onclick="run('package',{dest:curWs})">Make self-contained (copy software in)</button></div>

 <div class="panel"><h3>Scanner &amp; tools (auto-detected)</h3>
  <div class="hint" id="scan-note">The scanner is chosen automatically: diskindexer.exe on Windows (NTFS), localindex.py here. Edit only for exotic setups.</div>
  <div class="row">
  <div><label>diskindexer.exe (Windows)</label><input id="p-di" class="path"></div>
  <div><label>localindex.py (Linux/macOS)</label><input id="p-li" class="path"></div>
  <div><label>diskpuller.py</label><input id="p-dp" class="path"></div>
  <div><label>cloudsync.py</label><input id="p-cs" class="path"></div>
  <div><label>rclone binary</label><input id="p-rc" class="path"></div>
 </div><button class="small" onclick="savePaths()">Save tool paths</button>
 <button class="small" onclick="refreshRemotes()">Check rclone remotes (auth test)</button>
 <span id="cfgsha" class="dim"></span></div>

 <div class="panel"><h3>Stage setup (mediatypes.cfg)</h3>
  <div class="hint">Tick the file types to index per stage. Saved into the workspace's config folder (a .bak backup is kept).</div>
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
function tab(n){['pipeline','browse','assist','settings','help'].forEach(k=>{$('tab-'+k).className=k===n?'on':'';$('sec-'+k).className=k===n?'':'hidden'});
 if(n==='browse'&&!$('b-dir').value&&curWs){$('b-dir').value=curDerived.manifests;loadManifests();}
 if(n==='help')loadHelp();
 if(n==='settings'&&!$('cfgcols').dataset.done&&curWs)loadCfg();}
['pipeline','browse','assist','settings','help'].forEach(k=>$('tab-'+k).onclick=()=>tab(k));
let last=0,timer=null,curWs=null,curDerived=null;
function poll(){fetch('/api/output?since='+last).then(r=>r.json()).then(o=>{last=o.last;
 const out=$('out');if(o.lines.length){if(out.textContent==='idle')out.textContent='';
  o.lines.forEach(l=>out.textContent+=l[1]+'\n');out.scrollTop=out.scrollHeight;}
 if(o.running===false&&o.exit_code!==null){out.className=o.exit_code===0?'':'err';say(o.exit_code===0?'finished OK':'FAILED (exit '+o.exit_code+')',o.exit_code!==0);wsRefresh();}
 if(o.running)timer=setTimeout(poll,900);else{clearTimeout(timer);timer=null;}});}
async function run(tool,args){if(timer){say('a run is already active',true);return;}
 const r=await fetch('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tool,args})});
 const o=await r.json();if(!o.ok){say(o.error||o.msg,true);return}
 say('started - see Pipeline output');const out=$('out');out.textContent='';out.className='';last=0;poll();}
// ---- workspace ----
async function wsRefresh(){const s=await(await fetch('/api/workspace')).json();
 curWs=s.workspace;curDerived=s.status?s.status.derived:null;
 $('wsname').textContent=curWs?(' - '+curWs.split(/[\\/]/).filter(Boolean).pop()):' (no workspace)';
 $('w-path').value=curWs||'';
 if(!curWs){$('startcard').classList.remove('hidden');$('pipe').classList.add('hidden');$('recents').innerHTML='';
  (s.recent||[]).forEach(p=>{const b=document.createElement('button');b.className='small';b.textContent='Open '+p;
   b.onclick=()=>openWS(p);$('recents').appendChild(b);});return;}
 $('startcard').classList.add('hidden');$('pipe').classList.remove('hidden');
 const st=s.status;if(st){const chips={'scan':'scanned','resolve':'deduped','pull':'archived','finalize':'finalized','cloud':'cloud-prep'};
  for(const k in chips){const c=$('chip-'+k);if(!c)continue;
   c.className='chip '+(st.steps[k]?'ok':'no');c.textContent=st.steps[k]?chips[k]+' \u2713':'not yet';}
  $('scanned-list').textContent=st.labels&&st.labels.length?('Scanned disks: '+st.labels.join(', ')):'';
  if(!$('st5-src').value)$('st5-src').value=st.derived.archive;
  if(!$('st5-sub').value)$('st5-sub').value='inbox/'+curWs.split(/[\\/]/).filter(Boolean).pop();
  if(!$('b-dir').value)$('b-dir').value=st.derived.manifests;
  if(!$('w-archive').value)$('w-archive').value=st.derived.archive;
  if(!$('w-remote').value&&st.derived.remote)$('w-remote').value=st.derived.remote;
  if(!$('w-md5r').value&&st.derived.md5_remote)$('w-md5r').value=st.derived.md5_remote;
  if(!$('w-trash').value&&st.derived.trash_remote)$('w-trash').value=st.derived.trash_remote;}}
function showStart(){$('startcard').classList.remove('hidden');wsRefresh();tab('pipeline');}
async function createWS(){const path=v('ws-new');if(!path){say('pick a folder for the new workspace first',true);return;}
 const r=await fetch('/api/workspace',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'create',path:path,archive:v('ws-archive'),remote:v('ws-remote')})});
 const o=await r.json();if(!o.ok){say(o.error,true);return}
 say('workspace ready');wsRefresh();}
async function openWS(path){const r=await fetch('/api/workspace',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'open',path:path})});
 const o=await r.json();if(!o.ok){say(o.error,true);return}wsRefresh();}
async function saveWS(){if(!curWs){say('open a workspace first',true);return;}
 const r=await fetch('/api/workspace',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'save',archive:v('w-archive'),remote:v('w-remote'),md5_remote:v('w-md5r'),trash_remote:v('w-trash')})});
 const o=await r.json();say(o.ok?'workspace settings saved':(o.error||'save failed'),!o.ok);if(o.ok)wsRefresh();}
// ---- tools/settings ----
async function savePaths(){await fetch('/api/state',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({'diskindexer':v('p-di'),'localindex':v('p-li'),'diskpuller':v('p-dp'),'cloudsync':v('p-cs'),'rclone':v('p-rc')})});say('tool paths saved');}
async function refreshRemotes(){const s=await(await fetch('/api/remotes')).json();
 say(s.error?('rclone: '+s.error):((s.remotes||[]).length+' remotes found on this machine'),!!s.error);}
async function showCfg(){const s=await(await fetch('/api/state')).json();if(s.cfg_sha256)$('cfgsha').textContent='cfg sha256: '+s.cfg_sha256.slice(0,16)+'...';}
async function init(){const s=await(await fetch('/api/state')).json();$('ver').textContent='v'+s.version.split(' ')[0];
 $('plat').textContent='('+s.platform+')';
 $('p-di').value=s.saved.diskindexer||'';$('p-li').value=s.saved.localindex||'';$('p-dp').value=s.saved.diskpuller||'';
 $('p-cs').value=s.saved.cloudsync||'';$('p-rc').value=s.saved.rclone||'rclone';
 $('scan-note').textContent='Scanner chosen automatically: diskindexer.exe on Windows, localindex.py here ('+s.platform+'). Edit only for exotic setups.';
 document.querySelectorAll('input.path').forEach(inp=>{const w=document.createElement('div');w.className='pathrow';
  const b=document.createElement('button');b.className='pick';b.textContent='...';b.title='pick a folder';
  b.onclick=e=>{e.preventDefault();pickOpen(inp.id);};
  inp.replaceWith(w);w.appendChild(b);w.appendChild(inp);});
 if(s.platform==='win32'){['st1-label'].forEach(()=>{});}
 wsRefresh();}
// ---- browse ----
let DISKS=[];
async function loadManifests(){const d=v('b-dir')||curDerived&&curDerived.manifests;if(!d){say('no manifests dir yet - scan a disk first',true);return;}
 const o=await(await fetch('/api/manifests?dir='+encodeURIComponent(d))).json();
 if(o.error){say(o.error,true);return;}
 DISKS=o.disks;const dd=$('b-disk');dd.innerHTML='<option value="">(all)</option>';
 const ss=$('b-stage');const stages=new Set();o.disks.forEach(x=>{const op=document.createElement('option');op.value=x.label;op.textContent=x.label+' ('+x.files+' files)';dd.appendChild(op);Object.keys(x.stages).forEach(s=>stages.add(s));});
 ss.innerHTML='<option value="">(all)</option>';[...stages].sort().forEach(s=>{const op=document.createElement('option');op.value=s;op.textContent=s;ss.appendChild(op);});
 $('disks').innerHTML=o.disks.length?'':'<span class="dim">no manifests found</span>';
 say(o.disks.length?o.disks.length+' disk(s) loaded':'no manifests found',!o.disks.length);
 loadRecords();}
async function loadRecords(){const d=v('b-dir')||curDerived&&curDerived.manifests;if(!d){say('no manifests dir',true);return;}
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
// ---- assist ----
async function askAssist(){const p=v('a-q');if(!p){say('type a question first',true);return;}
 $('assistOut').textContent='... thinking ...';$('proposal').innerHTML='';
 const o=await(await fetch('/api/assist',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({prompt:p,history:[]})})).json();
 $('assistOut').textContent=o.reply||('(no reply)');
 const pr=$('proposal');
 if(o.proposal&&o.proposal.tool){const box=document.createElement('div');box.className='proposal';
  const pre=document.createElement('pre');pre.textContent=JSON.stringify(o.proposal,null,1);box.appendChild(pre);
  const btn=document.createElement('button');btn.className='act';btn.style.margin='0';btn.textContent='Run this step';
  btn.onclick=()=>{wsRefresh();say('step proposed - check the Pipeline tab and run it there');};box.appendChild(btn);pr.appendChild(box);}
 else pr.innerHTML='';}
async function loadHelp(){if($('help').dataset.done)return;const h=await(await fetch('/api/runbook')).text();$('help').innerHTML=h;$('help').className='';$('help').dataset.done=1;}
// ---- visual config editor ----
const CFG_HEAD="; mediatypes.cfg - generated by mediaarchiver-gui\n; tool = exif | video | none; extensions: space-separated, no leading dot.\n\n";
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
   CFG_SETS[st.key].add(nv);renderCfg();renderPrev();};
  add.appendChild(inp);add.appendChild(btn);col.appendChild(add);
  cols.appendChild(col);});
 renderPrev();}
function renderPrev(){$('cfgprev').textContent=genCfgText();}
async function loadCfg(){$('cfgcols').dataset.done=1;
 const s=await(await fetch('/api/cfg-content')).json();
 if(s.error){$('cfgprev').textContent=s.error;return}
 parseCfg(s.content);renderCfg();}
async function saveCfg(){const r=await fetch('/api/cfg-content',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({content:genCfgText()})});
 const o=await r.json();say(o.error||('config saved'+(o.bak?' (backup kept)':'')),!!o.error);if(!o.error)showCfg();}
// ---- folder picker ----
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
    # one-run shell setup: python3 mediaarchiver-gui.py --init <folder>
    if len(sys.argv) > 2 and sys.argv[1] == "--init":
        path = os.path.abspath(sys.argv[2])
        ws_create(path)
        print("workspace ready: " + path)
        print("  manifests/ state/ index/ reports/ config/ + workspace.json created")
        print("start the GUI:  python3 %s" % sys.argv[0])
        return 0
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
