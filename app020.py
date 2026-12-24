#!/usr/bin/env python3
"""
Simple local media server: browse, play, move, delete JPEG and MP4 files
from a remote browser.

Pure Python standard library only -- no Flask, nothing to pip install.
Just run it:

    python3 app020.py [--dir /path/to/media] [--port 8000] [--host 0.0.0.0]

User accounts (optional): exactly 4 users plus a fallback account, all
given on the command line:

    python3 app020.py --user alice secret /data/alice 1 10G \
                   --user bob hunter2 /data/bob 1 0 \
                   --user carol pw /data/carol 0 0 \
                   --user dave pw /data/dave 1 5G \
                   --fallback /data/guest 0 0

Each --user takes NAME PASSWORD ROOT WRITE QUOTA (WRITE is 1/0, QUOTA is
bytes, 0 = unlimited, suffixes K/M/G/T allowed). The fallback account has
no name/password: it cannot log in, but a valid username with a wrong
password logs in as the fallback account. With no --user flags the server
runs as before, with no login and a single media root.

Then open http://<your-linux-ip>:8000 in a remote browser.
"""
import argparse
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

VERSION = "V0.20"

ALLOWED_IMAGE = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
ALLOWED_VIDEO = {".mp4", ".webm", ".mov"}
ALLOWED_ALL = ALLOWED_IMAGE | ALLOWED_VIDEO

MEDIA_ROOT = os.path.realpath("media")

# Most recently opened folders (relative paths, "" = media root), newest first.
RECENT_FOLDERS = []
RECENT_MAX = 10

# Server-side sessions: token -> dict(user=..., session_sum=..., sort=...,
# dir=...). The browser only holds the random token in a cookie, so login
# sessions reset on restart.
SESSIONS = {}
SESSION_COOKIE = "session"
_LOCK = threading.Lock()

# --- user accounts -------------------------------------------------------
# Exactly 4 users + 1 fallback, all from the command line (see main()).
# With no --user flags, USERS stays empty and the server runs as before:
# no login, single MEDIA_ROOT, full write access.
FALLBACK_KEY = "__fallback__"


class Account:
    """One account: name/password are None for the fallback account,
    which can never log in directly."""

    def __init__(self, name, password, root, write, quota):
        self.name = name
        self.password = password
        self.root = root
        self.write = write
        self.quota = quota  # bytes; 0 = unlimited


USERS = []       # list[Account], exactly 4 when configured
FALLBACK = None  # Account or None


class HttpError(Exception):
    """Abort the request with an HTTP status and a short message."""

    def __init__(self, status, message=""):
        super().__init__(message)
        self.status = status
        self.message = message


def abort(status, message=""):
    raise HttpError(status, message)


def parse_bool(s):
    if str(s).lower() in ("1", "true", "yes", "on"):
        return True
    if str(s).lower() in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"bad boolean value: {s!r} (use 1/0)")


def parse_quota(s):
    """Bytes, with optional K/M/G/T suffix (powers of 1024). 0 = unlimited."""
    text = str(s).strip().upper()
    mult = 1
    if text and text[-1] in "KMGT":
        mult = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[text[-1]]
        text = text[:-1]
    try:
        value = int(text) * mult
    except ValueError:
        raise ValueError(f"bad quota: {s!r} (bytes, 0 = unlimited, K/M/G/T allowed)")
    if value < 0:
        raise ValueError("quota must not be negative")
    return value


def parse_accounts(user_specs, fallback_spec):
    """Validate --user/--fallback args. Returns (users, fallback).
    Raises ValueError on any violation; no users at all = legacy mode."""
    if not user_specs and fallback_spec is None:
        return [], None
    if not user_specs or fallback_spec is None:
        raise ValueError("user accounts require exactly 4 --user entries and one --fallback")
    if len(user_specs) != 4:
        raise ValueError(f"exactly 4 users are required, got {len(user_specs)}")
    users, names = [], set()
    for name, password, root, write, quota in user_specs:
        if not name or name in names:
            raise ValueError(f"duplicate or empty username: {name!r}")
        names.add(name)
        users.append(Account(name, password, os.path.realpath(root),
                             parse_bool(write), parse_quota(quota)))
    root, write, quota = fallback_spec
    fallback = Account(None, None, os.path.realpath(root),
                       parse_bool(write), parse_quota(quota))
    return users, fallback


# --- request / response plumbing -----------------------------------------

class CountingReader:
    """Wraps the request body stream, never reading past Content-Length,
    and tracking how much is left so the connection can be drained."""

    def __init__(self, rfile, length):
        self.rfile = rfile
        self.remaining = length

    def read(self, n=-1):
        if self.remaining <= 0:
            return b""
        if n is None or n < 0 or n > self.remaining:
            n = self.remaining
        data = self.rfile.read(n)
        self.remaining -= len(data)
        return data


class FileBody:
    """A response body streamed from a file (a slice of it, for Range)."""

    def __init__(self, path, offset, length):
        self.path = path
        self.offset = offset
        self.length = length


class Ctx:
    """One HTTP request: method, path, query, headers, form, session."""

    def __init__(self, method, path, query, headers, body, content_length):
        self.method = method
        self.path = path
        self.query = query            # dict[str, list[str]]
        self.headers = headers        # dict with lowercased keys
        self.body = body              # CountingReader
        self.content_length = content_length
        self.form = {}                # dict[str, list[str]], after read_form()
        self.session = {}
        self.session_token = None
        self.set_cookie = None        # Set-Cookie header value, when needed

    def arg(self, name, default=""):
        vals = self.query.get(name)
        return vals[0] if vals else default

    def arg_list(self, name):
        return self.query.get(name, [])

    def field(self, name, default=""):
        vals = self.form.get(name)
        return vals[0] if vals else default

    def field_list(self, name):
        return self.form.get(name, [])

    def read_form(self):
        """Read and parse an application/x-www-form-urlencoded body."""
        raw = self.body.read(self.content_length)
        self.form = parse_qs(raw.decode("utf-8", "replace"),
                             keep_blank_values=True)


def esc(s):
    """Escape a string for HTML text and double-quoted attributes."""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;")
            .replace("'", "&#39;"))


def js_confirm_arg(s):
    """Escape a string for confirm('...') inside a double-quoted
    onsubmit attribute (JS-escape first, then HTML-escape)."""
    s = (str(s).replace("\\", "\\\\").replace("'", "\\'")
         .replace("\n", "\\n").replace("\r", "\\r"))
    return esc(s)


def html_resp(text, status=200):
    return status, [("Content-Type", "text/html; charset=utf-8")], \
        text.encode("utf-8")


def redirect_resp(location):
    body = ('<!doctype html><title>Redirect</title>'
            f'<p><a href="{esc(location)}">Continue</a></p>').encode("utf-8")
    return 302, [("Location", location),
                 ("Content-Type", "text/html; charset=utf-8")], body


_REASONS = {400: "Bad Request", 403: "Forbidden", 404: "Not Found",
            405: "Method Not Allowed", 411: "Length Required",
            416: "Range Not Satisfiable", 500: "Internal Server Error"}


def error_resp(status, message=""):
    reason = _REASONS.get(status, "Error")
    text = ("<!doctype html><html><head><meta charset=\"utf-8\">"
            f"<title>{status} {reason}</title></head>"
            "<body style=\"font-family:system-ui,sans-serif;background:#111;"
            "color:#eee;text-align:center;padding:2rem\">"
            f"<h3>{status} {reason}</h3>"
            f"<p>{esc(message)}</p>"
            "<p><a href=\"/\" style=\"color:#7ab8ff\">← back to media server</a></p>"
            "</body></html>")
    return html_resp(text, status=status)


# --- accounts / sessions ---------------------------------------------------

def current_account(ctx):
    """The logged-in account for this request, or None (legacy mode or
    not logged in)."""
    if not USERS:
        return None
    key = ctx.session.get("user")
    if key is None:
        return None
    if key == FALLBACK_KEY:
        return FALLBACK
    for u in USERS:
        if u.name == key:
            return u
    return None


def active_root(ctx):
    """The media root for this request: the logged-in account's root,
    or MEDIA_ROOT in legacy mode."""
    acct = current_account(ctx)
    return acct.root if acct else MEDIA_ROOT


def require_write(ctx):
    """403 unless this request may write (legacy mode always may)."""
    acct = current_account(ctx)
    if USERS and (acct is None or not acct.write):
        abort(403, "This account does not have write permission")


def compute_session_sum(root):
    """Total bytes of all files under root (recursive). Errors skipped."""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total


def start_session(ctx, acct):
    """Log in as acct: record the account and, when a quota applies
    (write permission AND quota > 0), snapshot SessionSum once."""
    ctx.session["user"] = acct.name if acct.name is not None else FALLBACK_KEY
    if acct.write and acct.quota > 0:
        ctx.session["session_sum"] = compute_session_sum(acct.root)
    else:
        ctx.session["session_sum"] = None


def _new_session(ctx):
    """Give this request a fresh anonymous session and cookie."""
    token = secrets.token_urlsafe(24)
    with _LOCK:
        SESSIONS[token] = {}
        while len(SESSIONS) > 5000:  # keep the table bounded
            SESSIONS.pop(next(iter(SESSIONS)))
    ctx.session = SESSIONS[token]
    ctx.session_token = token
    ctx.set_cookie = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax"


def _load_session(ctx):
    token = None
    for part in ctx.headers.get("cookie", "").split(";"):
        part = part.strip()
        if part.startswith(SESSION_COOKIE + "="):
            token = part[len(SESSION_COOKIE) + 1:]
            break
    with _LOCK:
        sess = SESSIONS.get(token) if token else None
    if sess is None:
        _new_session(ctx)
    else:
        ctx.session = sess
        ctx.session_token = token


# --- paths -----------------------------------------------------------------

def safe_path(ctx, rel):
    """Resolve a user-supplied relative path, blocking traversal outside
    the active root (the logged-in account's root, or MEDIA_ROOT)."""
    root = os.path.realpath(active_root(ctx))
    p = os.path.realpath(os.path.join(root, rel)) if rel else root
    if p != root and not p.startswith(root + os.sep):
        abort(400, "Invalid path")
    return p


def rel_of(ctx, p):
    root = os.path.realpath(active_root(ctx))
    return os.path.relpath(p, root).replace(os.sep, "/")


def parent_rel(rel):
    """Parent of a relative path: "a/b" -> "a", "a" -> "", "" -> ""."""
    parts = [x for x in rel.split("/") if x not in ("", ".")]
    return "/".join(parts[:-1])


def record_recent(rel):
    rel = rel or ""
    with _LOCK:
        if rel in RECENT_FOLDERS:
            RECENT_FOLDERS.remove(rel)
        RECENT_FOLDERS.insert(0, rel)
        del RECENT_FOLDERS[RECENT_MAX:]


def recent_folders(ctx):
    """Recent folders that still exist, newest first."""
    root = os.path.realpath(active_root(ctx))
    out = []
    for r in list(RECENT_FOLDERS):
        p = os.path.realpath(os.path.join(root, r)) if r else root
        if p == root or (p.startswith(root + os.sep) and os.path.isdir(p)):
            out.append(r)
    return out


def unique_dest(dst):
    """If dst exists, append a decimal number: photo.jpg -> photo1.jpg -> photo2.jpg ..."""
    if not os.path.exists(dst):
        return dst
    folder, base = os.path.split(dst)
    stem, suffix = os.path.splitext(base)
    i = 1
    while True:
        candidate = os.path.join(folder, f"{stem}{i}{suffix}")
        if not os.path.exists(candidate):
            return candidate
        i += 1


def file_kind(p):
    ext = os.path.splitext(p)[1].lower()
    if ext in ALLOWED_IMAGE:
        return "image"
    if ext in ALLOWED_VIDEO:
        return "video"
    return "other"


THUMB_SUFFIX = "_tb"


def thumb_path(p):
    """Companion thumbnail path: photo.jpg -> photo_tb.jpg, movie.mp4 -> movie_tb.jpg"""
    folder, base = os.path.split(p)
    stem = os.path.splitext(base)[0]
    return os.path.join(folder, f"{stem}{THUMB_SUFFIX}.jpg")


def is_thumb_file(p):
    """True for companion thumbnails themselves (never listed as files)."""
    return os.path.basename(p).lower().endswith(THUMB_SUFFIX + ".jpg")


def _make_thumb(src, dst, video):
    """Create dst as a 256x256-max JPEG of src, using ffmpeg for both images
    (plain scale) and videos (frame grab at ~0.5s, scaled)."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not installed")
    args = ["ffmpeg", "-y", "-v", "error"]
    if video:
        args += ["-ss", "0.5"]
    args += ["-i", src]
    if video:
        args += ["-vframes", "1"]
    args += ["-vf", "scale=256:256:force_original_aspect_ratio=decrease", dst]
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode != 0 or not os.path.exists(dst):
        raise RuntimeError("ffmpeg thumbnail failed")


def ensure_thumb(p):
    """Create the 256x256 _tb.jpg thumbnail for an image/video if missing,
    using ffmpeg. Never raises; returns the thumbnail path, or None when it
    can't be made (unsupported type, corrupt file, or ffmpeg missing)."""
    try:
        if is_thumb_file(p) or file_kind(p) not in ("image", "video"):
            return None
        tb = thumb_path(p)
        if os.path.exists(tb):
            return tb
        _make_thumb(p, tb, video=(file_kind(p) == "video"))
        return tb if os.path.exists(tb) else None
    except Exception:
        return None


def delete_thumb(p):
    """Remove the companion thumbnail of p, if any. Never raises."""
    try:
        if not is_thumb_file(p):
            os.remove(thumb_path(p))
    except Exception:
        pass


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def human_time(ts):
    """File time for the listing: server-local YYYY-MM-DD HH:MM:SS."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


# --- pages -----------------------------------------------------------------
# Plain string building (no template engine). The markup, ids, classes and
# JavaScript are the same as the old Jinja templates produced.

_BROWSE_JS = """
<script>
const all = document.getElementById('selectall');
if (all) all.addEventListener('change', () => {
  document.querySelectorAll('input[name=selected]').forEach(c => c.checked = all.checked);
});
function requireSelected(){
  const n = document.querySelectorAll('input[name=selected]:checked').length;
  if(!n){ alert('Select at least one file first.'); return false; }
  return true;
}
document.getElementById('s4btn')?.addEventListener('click', () => {  const boxes = Array.from(document.querySelectorAll('input[name=selected]'));
  let last = -1;
  boxes.forEach((c, i) => { if (c.checked) last = i; });
  let added = 0;
  for (let i = last + 1; i < boxes.length && added < 4; i++) {
    if (!boxes[i].checked) { boxes[i].checked = true; added++; }
  }
});
const picker = document.getElementById('filepicker');
if (picker) picker.addEventListener('change', e => {
  const files = e.target.files;
  if (!files.length) return;
  const box = document.getElementById('upbox');
  const drop = document.getElementById('updrop');
  const status = document.getElementById('upstatus');
  const bar = document.getElementById('upbar');
  const cancelBtn = document.getElementById('upcancel');
  const closeBtn = document.getElementById('upclose');
  const fmt = n => n < 1024 ? n + ' B' : n < 1048576 ? (n/1024).toFixed(1) + ' KB' : (n/1048576).toFixed(2) + ' MB';
  let totalSize = 0;
  for (const f of files) totalSize += f.size;
  document.getElementById('uptitle').textContent = 'Uploading ' + files.length + ' file(s)…';
  status.textContent = 'Received: 0 / ' + fmt(totalSize);
  bar.style.width = '0%';
  cancelBtn.style.display = '';
  closeBtn.style.display = 'none';
  box.style.display = '';
  drop.style.display = '';
  const xhr = new XMLHttpRequest();
  let latest = {loaded: 0, total: totalSize};
  xhr.upload.onprogress = ev => { latest = {loaded: ev.loaded, total: ev.total || totalSize}; };
  const render = () => {
    const pct = latest.total ? Math.round(100 * latest.loaded / latest.total) : 0;
    status.textContent = 'Received: ' + fmt(latest.loaded) + ' / ' + fmt(latest.total) + ' (' + pct + '%)';
    bar.style.width = pct + '%';
  };
  render();
  const timer = setInterval(render, 2000);  // refresh the amounts every 2s
  const finish = () => { clearInterval(timer); picker.value = ''; };
  xhr.onload = () => {
    render();
    if (xhr.status === 200) {
      status.textContent = 'Done — ' + fmt(latest.loaded) + ' received.';
      bar.style.width = '100%';
      finish();
      setTimeout(() => location.reload(), 600);
    } else {
      status.textContent = 'Upload failed (HTTP ' + xhr.status + ').';
      cancelBtn.style.display = 'none';
      closeBtn.style.display = '';
      finish();
    }
  };
  xhr.onerror = () => {
    status.textContent = 'Upload failed (network error).';
    cancelBtn.style.display = 'none';
    closeBtn.style.display = '';
    finish();
  };
  xhr.onabort = () => { finish(); box.style.display = 'none'; drop.style.display = 'none'; };
  cancelBtn.onclick = () => xhr.abort();
  closeBtn.onclick = () => { box.style.display = 'none'; drop.style.display = 'none'; };
  xhr.open('POST', '/upload');
  xhr.send(new FormData(document.getElementById('uploadform')));
});
</script>
</body></html>
"""


def browse_page(rel, dirs, files, crumbs, parent, can_write, logged_in,
                sum_text, quota_text, sort, direction):
    out = ["""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Media Server</title>
<style>
body{font-family:system-ui,sans-serif;max-width:980px;margin:2rem auto;padding:0 1rem;background:#111;color:#eee}
a{color:#7ab8ff}.row{display:flex;align-items:center;gap:.6rem;padding:.45rem .2rem;border-bottom:1px solid #2a2a2a}
.row:hover{background:#1a1a1a}.name{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.badge{font-size:.75rem;background:#2a2a2a;border-radius:6px;padding:.15rem .5rem;color:#bbb;white-space:nowrap}
form.inline{display:inline}button{background:#2a2a2a;color:#eee;border:1px solid #444;border-radius:8px;padding:.35rem .7rem;cursor:pointer}
button.danger{background:#5a1f1f;border-color:#a33}button.primary{background:#2a6a2a;border-color:#3a8a3a;color:#fff}
input[type=text]{background:#1c1c1c;color:#eee;border:1px solid #444;border-radius:8px;padding:.4rem .6rem;width:100%}
.crumb{margin-bottom:1rem;color:#aaa}
.thumb{width:96px;height:64px;object-fit:cover;border-radius:8px;background:#000;flex-shrink:0}
.toolbar{display:flex;gap:.6rem;align-items:center;background:#1a1a1a;border:1px solid #2a2a2a;border-radius:10px;padding:.6rem .8rem;margin-bottom:1rem;position:sticky;top:0}
.toolbar label{color:#bbb;font-size:.9rem}
.uploadlabel{display:inline-block;background:#2a2a2a;color:#eee;border:1px solid #444;border-radius:8px;padding:.35rem .7rem;cursor:pointer}
.uploadlabel:hover{background:#333}
input[type=checkbox]{width:18px;height:18px;accent-color:#7ab8ff}
</style></head><body>
<h2>📁 Media Server</h2>
"""]
    if logged_in:
        out.append('<p style="color:#aaa"><a href="/logout">Log out</a></p>\n')
    out.append(f'<div class="crumb">{crumbs}</div>\n')
    out.append(f"""
<form method="get" action="/" style="margin-bottom:1rem;display:flex;gap:.6rem;align-items:center;flex-wrap:wrap">
<input type="hidden" name="path" value="{esc(rel)}">
<label style="color:#bbb;font-size:.9rem">Sort by:
<select name="sort" style="background:#1c1c1c;color:#eee;border:1px solid #444;border-radius:8px;padding:.35rem .6rem">
<option value="name" {'selected' if sort == 'name' else ''}>Name</option>
<option value="time" {'selected' if sort == 'time' else ''}>Upload time</option>
</select></label>
<label style="color:#bbb;font-size:.9rem">Order:
<select name="dir" style="background:#1c1c1c;color:#eee;border:1px solid #444;border-radius:8px;padding:.35rem .6rem">
<option value="asc" {'selected' if direction == 'asc' else ''}>Ascending</option>
<option value="desc" {'selected' if direction == 'desc' else ''}>Descending</option>
</select></label>
<button>Sort</button>
</form>
""")
    if can_write:
        out.append(f"""
<form method="post" action="/mkdir" style="margin-bottom:1rem;display:flex;gap:.6rem;align-items:center">
<input type="hidden" name="cur_path" value="{esc(rel)}">
<input type="text" name="name" placeholder="New folder name" required style="max-width:280px">
<button class="primary" title="Create a new directory here">+</button>
</form>
""")
    if parent is not None:
        out.append(f'<div class="row"><div class="name">'
                   f'<a href="/?path={quote(parent)}">⬆️ .. (up)</a></div></div>\n')
    # Folder rows stay OUTSIDE #bulkform: nested forms are invalid HTML and
    # browsers drop the file checkboxes, breaking bulk operations.
    for d in dirs:
        out.append(f'<div class="row"><div class="name">📁 '
                   f'<a href="/?path={quote(d["rel"])}">{esc(d["name"])}</a></div>\n'
                   '<span class="badge">folder</span>\n')
        if can_write:
            out.append(
                f'<form class="inline" method="post" action="/delete" '
                f'onsubmit="return confirm(\'Delete folder {js_confirm_arg(d["name"])} '
                f'and everything inside?\')">\n'
                f'<input type="hidden" name="path" value="{esc(d["rel"])}">'
                '<button class="danger">Delete</button></form>\n'
                f'<a href="/move?path={quote(d["rel"])}">'
                '<button type="button">Move</button></a>')
        out.append('</div>\n')
    out.append(f"""
<form id="bulkform" method="post">
<input type="hidden" name="cur_path" value="{esc(rel)}">
""")
    if can_write:
        out.append("""<div class="toolbar">
<input type="checkbox" id="selectall" title="Select all">
<label for="selectall">Select all</label>
<button type="button" id="s4btn" title="Select 4 more files starting from the last selected one">S4</button>
<span style="flex:1"></span>
<label for="filepicker" class="uploadlabel" title="Upload files to this folder">⬆️ Upload</label>
<input type="file" id="filepicker" name="files" multiple hidden form="uploadform">
<button type="submit" formaction="/bulk_delete" class="danger"
  onclick="return confirm('Delete selected files?') && requireSelected()">🗑️ Delete selected</button>
<button type="submit" formaction="/bulk_move" formmethod="get" class="primary"
  onclick="return requireSelected()">📦 Move selected</button>
<button type="submit" formaction="/bulk_merge" formmethod="get" class="primary"
  onclick="return requireSelected()">🎬 Merge videos</button>
</div>
""")
    icons = {"image": "🖼️", "video": "🎬"}
    for f in files:
        out.append('<div class="row">\n'
                   f'<input type="checkbox" name="selected" value="{esc(f["rel"])}">\n')
        if f["thumb_rel"]:
            out.append(f'<a href="/view?path={quote(f["rel"])}" target="_blank" '
                       f'rel="noopener"><img class="thumb" '
                       f'src="/media/{quote(f["thumb_rel"])}" loading="lazy" alt=""></a>\n')
        out.append(f'<div class="name">{icons.get(f["kind"], "📄")} '
                   f'<a href="/view?path={quote(f["rel"])}" target="_blank" '
                   f'rel="noopener">{esc(f["name"])}</a><br>'
                   f'<span class="badge">{f["kind"]} · {f["size"]} · {f["time"]}</span></div>\n'
                   f'<a href="/view?path={quote(f["rel"])}" target="_blank" '
                   'rel="noopener"><button type="button">Play / View</button></a>\n'
                   '</div>\n')
    out.append(f"""</form>

<form id="uploadform" action="/upload" method="post" enctype="multipart/form-data">
<input type="hidden" name="cur_path" value="{esc(rel)}">
</form>
""")
    if not dirs and not files:
        out.append('<p style="color:#888">Empty folder.</p>\n')
    out.append('<hr style="border-color:#2a2a2a;margin-top:2rem">\n')
    if sum_text is not None:
        out.append(f'<p style="color:#888;font-size:.9rem">SessionSum: {esc(sum_text)}'
                   f' · Quota: {esc(quota_text)}</p>\n')
    out.append("""<div id="updrop" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:50"></div>
<div id="upbox" style="display:none;position:fixed;left:50%;top:30%;transform:translateX(-50%);background:#1a1a1a;border:1px solid #444;border-radius:12px;padding:1.2rem 1.5rem;z-index:51;min-width:280px;max-width:90vw">
<div id="uptitle" style="margin-bottom:.6rem">Uploading…</div>
<div id="upstatus" style="color:#bbb;margin-bottom:.6rem">Received: 0</div>
<div style="background:#2a2a2a;border-radius:6px;height:14px;overflow:hidden"><div id="upbar" style="background:#2a6a2a;height:100%;width:0%"></div></div>
<div style="margin-top:.8rem;display:flex;gap:.6rem"><button id="upcancel">Cancel</button><button id="upclose" style="display:none">Close</button></div>
</div>
""")
    out.append(_BROWSE_JS)
    return "".join(out)


def view_page(name, kind, rel, parent, prev_rel, next_rel, pos, total, can_write):
    out = [f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(name)}</title>
<style>body{{font-family:system-ui,sans-serif;background:#111;color:#eee;text-align:center;padding:1rem}}
img,video{{max-width:95vw;max-height:80vh;border-radius:12px;background:#000}}
a{{color:#7ab8ff}} .bar{{margin:1rem;display:flex;gap:.6rem;justify-content:center;align-items:center;flex-wrap:wrap}}
button{{background:#2a2a2a;color:#eee;border:1px solid #444;border-radius:8px;padding:.45rem .9rem;cursor:pointer}}
button.danger{{background:#5a1f1f;border-color:#a33}}
button:disabled{{opacity:.35;cursor:default}}
.pos{{color:#888;font-size:.9rem;min-width:4em}}</style></head><body>
<p><a href="/?path={quote(parent)}">← back</a></p>
<h3>{esc(name)}</h3>
<div class="bar">
"""]
    if prev_rel:
        out.append(f'<a href="/view?path={quote(prev_rel)}"><button>◀ Prev</button></a>\n')
    else:
        out.append('<button disabled>◀ Prev</button>\n')
    out.append(f'<span class="pos">{pos} / {total}</span>\n')
    if next_rel:
        out.append(f'<a href="/view?path={quote(next_rel)}"><button>Next ▶</button></a>\n')
    else:
        out.append('<button disabled>Next ▶</button>\n')
    out.append('</div>\n')
    if kind == "image":
        out.append(f'<img src="/media/{quote(rel)}" alt="{esc(name)}">\n')
    elif kind == "video":
        out.append(f'<video src="/media/{quote(rel)}" controls autoplay loop playsinline></video>\n')
    else:
        out.append(f'<p>Cannot preview this file type. '
                   f'<a href="/media/{quote(rel)}" download>Download</a></p>\n')
    out.append(f"""<div class="bar">
<a href="/media/{quote(rel)}" download><button>Download</button></a>
<button type="button" onclick="window.close()">✖ Close tab</button>
""")
    if can_write:
        out.append(f'<a href="/move?path={quote(rel)}"><button>Move / Rename</button></a>\n'
                   f'<form method="post" action="/delete" '
                   f'onsubmit="return confirm(\'Delete {js_confirm_arg(name)}?\')" '
                   'style="display:inline">\n'
                   f'<input type="hidden" name="path" value="{esc(rel)}">\n'
                   '<input type="hidden" name="from_view" value="1">'
                   '<button class="danger">Delete</button></form>')
    out.append('</div>\n<script>\ndocument.addEventListener(\'keydown\', e => {\n')
    if prev_rel:
        out.append(f"  if(e.key==='ArrowLeft') location.href='/view?path={quote(prev_rel)}';\n")
    if next_rel:
        out.append(f"  if(e.key==='ArrowRight') location.href='/view?path={quote(next_rel)}';\n")
    out.append('});\n</script>\n</body></html>\n')
    return "".join(out)


def close_page(parent):
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>No more files</title>
<style>body{{font-family:system-ui,sans-serif;max-width:600px;margin:2rem auto;padding:0 1rem;background:#111;color:#eee;text-align:center}}
a{{color:#7ab8ff}}button{{background:#2a2a2a;color:#eee;border:1px solid #444;border-radius:8px;padding:.45rem .9rem;cursor:pointer}}</style></head><body>
<p>No more files to play in this folder.</p>
<p><a href="/?path={quote(parent)}">← back to folder</a></p>
<p><button onclick="window.close()">✖ Close tab</button></p>
<script>window.close();</script>
</body></html>
"""


def _small_page(title, body):
    """Shared shell for the move/merge/login pages."""
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:600px;margin:2rem auto;padding:0 1rem;background:#111;color:#eee}}
input{{background:#1c1c1c;color:#eee;border:1px solid #444;border-radius:8px;padding:.5rem .7rem;width:100%;margin:.4rem 0}}
button{{background:#2a6a2a;color:#fff;border:none;border-radius:8px;padding:.55rem 1.1rem;cursor:pointer}}a{{color:#7ab8ff}}
li{{color:#bbb;font-size:.9rem}}.note{{color:#888;font-size:.9rem}}.err{{color:#ff7b7b}}</style></head><body>
{body}</body></html>
"""


def bulk_move_page(files, cur, recent):
    items = "".join(f"<li>{esc(f)}</li>" for f in files)
    hidden = "".join(f'<input type="hidden" name="selected" value="{esc(f)}">'
                     for f in files)
    options = "".join(f'<option value="{esc(f)}">' for f in recent)
    body = f"""<p><a href="/?path={quote(cur)}">← back</a></p>
<h3>Move {len(files)} file(s)</h3>
<ul>{items}</ul>
<form method="post" action="/bulk_move">
{hidden}
<input type="hidden" name="cur" value="{esc(cur)}">
<label>Destination folder (relative to media root, e.g. <code>vacation/2026</code> — blank = current folder):</label>
<input type="text" name="dest" list="recentfolders" placeholder="folder/name" value="">
<datalist id="recentfolders">
{options}
</datalist>
"""
    if recent:
        buttons = "".join(
            f'<button type="button" class="destbtn" data-dest="{esc(f)}">'
            f'{esc(f) if f else "(media root)"}</button>' for f in recent)
        body += f"""<p style="margin:.6rem 0 .2rem;color:#bbb;font-size:.9rem">Recent destinations:</p>
<div style="display:flex;gap:.5rem;flex-wrap:wrap;margin-bottom:.6rem">
{buttons}
</div>
<script>
document.querySelectorAll('.destbtn').forEach(b => b.addEventListener('click', () => {{
  document.querySelector('input[name=dest]').value = b.dataset.dest;
  b.form.submit();
}}));
</script>
"""
    body += "<button>Move all here</button>\n</form>\n"
    return _small_page("Move selected", body)


def merge_page(files, cur):
    items = "".join(f"<li>{esc(f)}</li>" for f in files)
    hidden = "".join(f'<input type="hidden" name="selected" value="{esc(f)}">'
                     for f in files)
    body = f"""<p><a href="/?path={quote(cur)}">← back</a></p>
<h3>Merge {len(files)} clip(s) into one video</h3>
<p class="note">Clips are joined in the order listed below (same as the folder listing). Non-video files in your selection are skipped. Requires ffmpeg on the server.</p>
<ol>{items}</ol>
<form method="post" action="/bulk_merge">
{hidden}
<input type="hidden" name="cur_path" value="{esc(cur)}">
<label>Output file name:</label>
<input type="text" name="outname" value="merged.mp4" required>
<button>Merge</button>
</form>
"""
    return _small_page("Merge videos", body)


def move_page(name, rel, parent, recent, is_dir):
    options = "".join(
        f'<option value="{esc(f)}">{esc(f) if f else "(media root)"}</option>'
        for f in recent)
    example = "vacation/newname" + ("" if is_dir else ".mp4")
    keep = "folder" if is_dir else "file"
    body = f"""<p><a href="/?path={quote(parent)}">← back</a></p>
<h3>Move / Rename</h3><p style="color:#aaa">{esc(rel)}</p>
<form method="post" action="/move">
<input type="hidden" name="src" value="{esc(rel)}">
<label>New location (relative to media root, e.g. <code>{example}</code>):</label>
<input type="text" name="dst" value="{esc(rel)}" required>
<label style="margin-top:.6rem;display:block">Or pick a recent folder (keeps the {keep} name):</label>
<select id="recentpick" style="background:#1c1c1c;color:#eee;border:1px solid #444;border-radius:8px;padding:.5rem .7rem;width:100%">
<option value="">— select a recent folder —</option>
{options}
</select>
<div style="margin-top:.8rem"><button>Move</button></div>
</form>
<script>
document.getElementById('recentpick').addEventListener('change', function(e){{
  var folder = e.target.value;
  var dst = document.querySelector('input[name=dst]');
  var cur = dst.value.replace(/\\/+$/,'');
  var base = cur.slice(cur.lastIndexOf('/')+1);
  dst.value = folder ? folder + '/' + base : base;
}});
</script>
"""
    return _small_page(f"Move {name}", body)


def login_page(error):
    err = f'<p class="err">{esc(error)}</p>\n' if error else ""
    body = f"""<h3>📁 Media Server — log in</h3>
{err}<form method="post" action="/login">
<label>Username</label><input type="text" name="username" required autofocus>
<label>Password</label><input type="password" name="password" required>
<div style="margin-top:.8rem"><button>Log in</button></div>
</form>
"""
    # login page is narrower than the other small pages
    return _small_page("Log in — Media Server", body).replace(
        "max-width:600px", "max-width:400px")


# --- routes ----------------------------------------------------------------

def browse(ctx):
    rel = ctx.arg("path", "")
    cur = safe_path(ctx, rel)
    if not os.path.exists(cur):
        abort(404)
    if os.path.isfile(cur):
        return redirect_resp("/view?path=" + quote(rel))
    record_recent(rel)
    # Listing order: query params win and are remembered in the session,
    # so the order survives uploads, deletes, and moves.
    sort = ctx.arg("sort", "") or ctx.session.get("sort", "name")
    if sort not in ("name", "time"):
        sort = "name"
    direction = ctx.arg("dir", "") or ctx.session.get("dir", "asc")
    if direction not in ("asc", "desc"):
        direction = "asc"
    ctx.session["sort"] = sort
    ctx.session["dir"] = direction
    dirs, files = [], []
    for name in sorted(os.listdir(cur), key=lambda n: n.lower()):
        child = os.path.join(cur, name)
        if is_thumb_file(child):
            continue  # companion thumbnails are not listed as files
        r = rel_of(ctx, child)
        if os.path.isdir(child):
            dirs.append({"name": name, "rel": r})
        elif os.path.isfile(child):
            st = os.stat(child)
            tb = ensure_thumb(child)  # create the _tb.jpg if missing
            files.append({"name": name, "rel": r,
                          "kind": file_kind(child),
                          "size": human_size(st.st_size),
                          "mtime": st.st_mtime,
                          "time": human_time(st.st_mtime),
                          "thumb_rel": rel_of(ctx, tb) if tb else None})
    # Folders always stay name-sorted above the files; the option orders
    # the files. "time" is the file's modification time — for files
    # uploaded through the app that is the upload time.
    reverse = direction == "desc"
    if sort == "time":
        files.sort(key=lambda f: (f["mtime"], f["name"].lower()), reverse=reverse)
    else:
        files.sort(key=lambda f: f["name"].lower(), reverse=reverse)
    # breadcrumbs
    crumbs = '<a href="/?path=">root</a>'
    acc = ""
    for part in [x for x in rel.split("/") if x not in ("", ".")]:
        acc = acc + "/" + part if acc else part
        crumbs += f' / <a href="/?path={quote(acc)}">{esc(part)}</a>'
    # parent=None hides the up row on root; parent="" goes to root
    parent = None if not rel else parent_rel(rel)
    acct = current_account(ctx)
    if acct is None:
        logged_in = False
        sum_text = quota_text = None
        can_write = True
    else:
        logged_in = True
        can_write = acct.write
        if acct.write and acct.quota > 0:
            sum_text = human_size(ctx.session.get("session_sum") or 0)
            quota_text = human_size(acct.quota)
        else:
            sum_text = "not tracked"
            quota_text = "unlimited"
    return html_resp(browse_page(rel, dirs, files, crumbs, parent, can_write,
                                 logged_in, sum_text, quota_text, sort, direction))


def _siblings(ctx, p):
    """All files in p's folder (thumbnails excluded), name order, as rels —
    the sequence the viewer's Prev/Next steps through."""
    parent_dir = os.path.dirname(p)
    out = []
    if os.path.isdir(parent_dir):
        for name in sorted(os.listdir(parent_dir), key=lambda n: n.lower()):
            child = os.path.join(parent_dir, name)
            if os.path.isfile(child) and not is_thumb_file(child):
                out.append(rel_of(ctx, child))
    return out


def view(ctx):
    rel = ctx.arg("path", "")
    p = safe_path(ctx, rel)
    if not os.path.isfile(p):
        abort(404)
    siblings = _siblings(ctx, p)
    prev_rel = next_rel = None
    pos = total = 0
    if rel in siblings:
        idx = siblings.index(rel)
        total = len(siblings)
        pos = idx + 1
        if idx > 0:
            prev_rel = siblings[idx - 1]
        if idx < len(siblings) - 1:
            next_rel = siblings[idx + 1]
    acct = current_account(ctx)
    return html_resp(view_page(os.path.basename(p), file_kind(p), rel,
                               parent_rel(rel), prev_rel, next_rel, pos, total,
                               acct.write if acct else True))


def media(ctx, rel):
    p = safe_path(ctx, rel)
    if not os.path.isfile(p):
        abort(404)
    size = os.path.getsize(p)
    mtime = os.path.getmtime(p)
    ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
    last_modified = time.strftime("%a, %d %b %Y %H:%M:%S GMT",
                                  time.gmtime(mtime))
    etag = f'"{size}-{int(mtime)}"'
    headers = [("Content-Type", ctype), ("Accept-Ranges", "bytes"),
               ("Last-Modified", last_modified), ("ETag", etag)]
    # Conditional requests: let the browser reuse its cached copy.
    inm = ctx.headers.get("if-none-match", "")
    if etag in [t.strip() for t in inm.split(",")]:
        return 304, headers, b""
    if ctx.headers.get("if-modified-since") == last_modified \
            and not ctx.headers.get("range"):
        return 304, headers, b""
    # Single-range requests (video seeking).
    m = re.match(r"bytes=(\d*)-(\d*)$",
                 ctx.headers.get("range", "").strip())
    if m and (m.group(1) or m.group(2)):
        if m.group(1) == "":  # suffix range: last N bytes
            suffix = int(m.group(2))
            start = max(0, size - suffix)
            end = size - 1
            if suffix == 0:
                start = size  # unsatisfiable, handled below
        else:
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
            end = min(end, size - 1)
        if start > end or start >= size:
            return 416, headers + [("Content-Range", f"bytes */{size}")], b""
        headers.append(("Content-Range", f"bytes {start}-{end}/{size}"))
        headers.append(("Content-Length", str(end - start + 1)))
        return 206, headers, FileBody(p, start, end - start + 1)
    headers.append(("Content-Length", str(size)))
    return 200, headers, FileBody(p, 0, size)


def login(ctx):
    if not USERS:
        return redirect_resp("/")
    if ctx.method == "GET":
        return html_resp(login_page(None))
    ctx.read_form()
    name = ctx.field("username", "").strip()
    password = ctx.field("password", "")
    acct = next((u for u in USERS if u.name == name), None)
    if acct is not None and secrets.compare_digest(
            acct.password.encode("utf-8"), password.encode("utf-8")):
        start_session(ctx, acct)
        return redirect_resp("/")
    if acct is not None:
        # Valid username but wrong password: the fallback account takes over.
        start_session(ctx, FALLBACK)
        return redirect_resp("/")
    return html_resp(login_page("Unknown username"))


def logout(ctx):
    with _LOCK:
        SESSIONS.pop(ctx.session_token, None)
    _new_session(ctx)
    return redirect_resp("/login")


def delete(ctx):
    require_write(ctx)
    ctx.read_form()
    rel = ctx.field("path", "")
    from_view = ctx.field("from_view", "")
    p = safe_path(ctx, rel)
    if not os.path.exists(p):
        abort(404)
    parent = parent_rel(rel)
    # Deleted from the viewer: find the next file in the viewer's name
    # order before the file disappears.
    was_file = os.path.isfile(p)
    next_rel = None
    if from_view and was_file:
        siblings = _siblings(ctx, p)
        if rel in siblings:
            idx = siblings.index(rel)
            if idx + 1 < len(siblings):
                next_rel = siblings[idx + 1]
    try:
        if os.path.isdir(p):
            shutil.rmtree(p)
        else:
            os.remove(p)
    except OSError as e:
        abort(500, str(e))
    delete_thumb(p)
    if from_view and was_file:
        if next_rel:
            return redirect_resp("/view?path=" + quote(next_rel))
        return html_resp(close_page(parent))
    return redirect_resp("/?path=" + quote(parent))


def mkdir(ctx):
    require_write(ctx)
    ctx.read_form()
    cur = ctx.field("cur_path", "")
    name = ctx.field("name", "").strip()
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        abort(400, "Invalid folder name")
    parent = safe_path(ctx, cur)
    if not os.path.isdir(parent):
        abort(404, "Folder not found")
    new = os.path.join(parent, name)
    if os.path.exists(new):
        abort(400, "A file or folder with that name already exists")
    os.mkdir(new)
    return redirect_resp("/?path=" + quote(cur))


def move(ctx):
    require_write(ctx)
    if ctx.method == "GET":
        rel = ctx.arg("path", "")
        p = safe_path(ctx, rel)
        if not os.path.exists(p):
            abort(404)
        return html_resp(move_page(os.path.basename(p), rel, parent_rel(rel),
                                   recent_folders(ctx), os.path.isdir(p)))
    ctx.read_form()
    src_rel = ctx.field("src", "")
    dst_rel = ctx.field("dst", "")
    src = safe_path(ctx, src_rel)
    dst = safe_path(ctx, dst_rel)
    if not os.path.exists(src):
        abort(404, "Source not found")
    src_is_dir = os.path.isdir(src)
    if os.path.isdir(dst):
        dst = os.path.join(dst, os.path.basename(src))  # keep the name
    if src_is_dir and (dst == src or dst.startswith(src + os.sep)):
        abort(400, "Cannot move a folder into itself")
    dst = unique_dest(dst)  # auto-rename on conflict: photo.jpg -> photo1.jpg
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if not src_is_dir:
        delete_thumb(src)  # drop the thumbnail at the old location
    shutil.move(src, dst)
    if not src_is_dir:
        ensure_thumb(dst)  # and recreate it next to the moved file
    return redirect_resp("/?path=" + quote(parent_rel(dst_rel)))


def bulk_delete(ctx):
    require_write(ctx)
    ctx.read_form()
    rels = ctx.field_list("selected")
    if not rels:
        abort(400, "No files selected")
    cur_path = ctx.field("cur_path", "")
    for rel in rels:
        p = safe_path(ctx, rel)
        if os.path.isfile(p):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            delete_thumb(p)
        # skip dirs silently for bulk file ops; single delete handles folders
    return redirect_resp("/?path=" + quote(cur_path))


def bulk_move(ctx):
    require_write(ctx)
    if ctx.method == "GET":
        rels = ctx.arg_list("selected")
        if not rels:
            abort(400, "No files selected")
        cur = ctx.arg("cur_path", "") or parent_rel(rels[0])
        return html_resp(bulk_move_page(rels, cur, recent_folders(ctx)))
    ctx.read_form()
    rels = ctx.field_list("selected")
    dest_rel = ctx.field("dest", "").strip()
    cur = ctx.field("cur", "")
    if not rels:
        abort(400, "No files selected")
    dest_dir = safe_path(ctx, dest_rel) if dest_rel else safe_path(ctx, cur)
    if not os.path.exists(dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
    if not os.path.isdir(dest_dir):
        abort(400, "Destination is not a folder")
    for rel in rels:
        src = safe_path(ctx, rel)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(dest_dir, os.path.basename(src))
        if os.path.realpath(dst) == os.path.realpath(src):
            continue
        dst = unique_dest(dst)  # auto-rename on conflict
        delete_thumb(src)
        shutil.move(src, dst)
        ensure_thumb(dst)
    parent = dest_rel if dest_rel else cur
    return redirect_resp("/?path=" + quote(parent))


def _ffconcat_line(p):
    # concat-demuxer file list entry; forward slashes work on every OS
    # (Windows backslashes would be misread as escapes), single quotes
    # are escaped ffmpeg-style
    return "file '" + p.replace(os.sep, "/").replace("'", "'\\''") + "'\n"


def bulk_merge(ctx):
    require_write(ctx)
    if ctx.method == "GET":
        rels = ctx.arg_list("selected")
        clips = [r for r in rels
                 if os.path.splitext(r)[1].lower() in ALLOWED_VIDEO]
        if not clips:
            abort(400, "No video files selected")
        cur = ctx.arg("cur_path", "") or parent_rel(clips[0])
        return html_resp(merge_page(clips, cur))
    ctx.read_form()
    rels = ctx.field_list("selected")
    clips = []
    for r in rels:
        p = safe_path(ctx, r)
        if os.path.isfile(p) and os.path.splitext(p)[1].lower() in ALLOWED_VIDEO:
            clips.append(p)
    if not clips:
        abort(400, "No video files selected")
    if shutil.which("ffmpeg") is None:
        abort(500, "ffmpeg is not installed on the server. Install it with: sudo apt install ffmpeg")
    outname = os.path.basename(
        (ctx.field("outname", "merged.mp4") or "merged.mp4").replace("\\", "/"))
    if not outname.lower().endswith(".mp4"):
        outname += ".mp4"
    cur_path = ctx.field("cur_path", "")
    outdir = safe_path(ctx, cur_path)
    os.makedirs(outdir, exist_ok=True)
    out = unique_dest(os.path.join(outdir, outname))
    acct = current_account(ctx)
    session_sum = ctx.session.get("session_sum")
    if acct is not None and session_sum is not None:
        # Quota applies: the merged output is about the sum of the clips
        # (stream copy), so check SessionSum + estimate before running.
        estimate = 0
        for clip in clips:
            try:
                estimate += os.path.getsize(clip)
            except OSError:
                pass
        if session_sum + estimate > acct.quota:
            abort(400, f"Quota exceeded: SessionSum {human_size(session_sum)} + "
                       f"merge {human_size(estimate)} exceeds quota "
                       f"{human_size(acct.quota)}")
    listfile = os.path.join(outdir, ".merge-" + secrets.token_hex(6) + ".txt")
    try:
        with open(listfile, "w", encoding="utf-8") as tf:
            for c in clips:
                tf.write(_ffconcat_line(c))
        proc = subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0",
             "-i", listfile, "-c", "copy", out],
            capture_output=True, text=True)
        if proc.returncode != 0:
            err = (proc.stderr or "")[-2000:]
            abort(500, f"ffmpeg failed to merge the clips: {err}")
    finally:
        if os.path.exists(listfile):
            os.remove(listfile)
    if session_sum is not None:
        # A successful merge adds the real output size to SessionSum.
        try:
            ctx.session["session_sum"] = session_sum + os.path.getsize(out)
        except OSError:
            pass
    return redirect_resp("/?path=" + quote(cur_path))


# --- upload (streaming multipart/form-data) --------------------------------
# The body is parsed as it arrives: file parts stream straight to temp
# files in the account root (renamed into place after the quota check),
# so a multi-GB upload never sits in RAM.

class _BytesSink:
    def __init__(self, limit=None):
        self.data = bytearray()
        self.limit = limit

    def write(self, chunk):
        self.data += chunk
        if self.limit is not None and len(self.data) > self.limit:
            abort(400, "Multipart field too large")


class _CountingSink:
    def __init__(self, fh):
        self.fh = fh
        self.count = 0

    def write(self, chunk):
        self.fh.write(chunk)
        self.count += len(chunk)


class _MultipartReader:
    """Buffered scanner over the request body. read_until() streams the
    bytes before a delimiter to a sink without holding them in memory;
    the last len(delim)-1 bytes are held back in case a delimiter
    straddles two socket reads."""

    def __init__(self, reader, boundary):
        self.reader = reader
        self.boundary = boundary  # bytes
        self.buf = b""
        self.eof = False

    def _fill(self):
        if self.eof:
            return False
        chunk = self.reader.read(65536)
        if not chunk:
            self.eof = True
            return False
        self.buf += chunk
        return True

    def read_until(self, delim, sink):
        """Stream bytes before delim to sink (None = discard). The
        delimiter is consumed. Returns True if it was found."""
        keep = len(delim) - 1
        while True:
            idx = self.buf.find(delim)
            if idx >= 0:
                if sink is not None and idx:
                    sink.write(self.buf[:idx])
                self.buf = self.buf[idx + len(delim):]
                return True
            if self.eof:
                if sink is not None and self.buf:
                    sink.write(self.buf)
                self.buf = b""
                return False
            if len(self.buf) > keep:
                flush = self.buf[:-keep] if keep else self.buf
                if sink is not None:
                    sink.write(flush)
                self.buf = self.buf[len(flush):]
            self._fill()

    def read_exact(self, n):
        while len(self.buf) < n and self._fill():
            pass
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


def _parse_multipart(ctx, spool_dir, files):
    """Parse the request body. Returns fields {name: [values]}; appends
    (filename, temp_path, size) to files for each file part."""
    ctype = ctx.headers.get("content-type", "")
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype)
    if not m:
        abort(400, "Expected multipart/form-data")
    boundary = (m.group(1) or m.group(2)).strip().encode("utf-8", "replace")
    mp = _MultipartReader(ctx.body, boundary)
    fields = {}
    if not mp.read_until(b"--" + boundary, None):
        return fields  # no parts at all
    while True:
        tail = mp.read_exact(2)
        if tail == b"--":
            break  # final boundary
        if tail != b"\r\n":
            abort(400, "Malformed multipart body")
        head_sink = _BytesSink(limit=65536)
        if not mp.read_until(b"\r\n\r\n", head_sink):
            abort(400, "Malformed multipart body")
        disp = ""
        for line in bytes(head_sink.data).split(b"\r\n"):
            if line.lower().startswith(b"content-disposition:"):
                disp = line.split(b":", 1)[1].decode("utf-8", "replace")
        name_m = re.search(r'(?:^|;)\s*name="([^"]*)"', disp)
        file_m = re.search(r'filename="([^"]*)"', disp)
        name = name_m.group(1) if name_m else ""
        delim = b"\r\n--" + boundary
        if file_m is not None:
            filename = file_m.group(1)
            if filename:
                tmp = os.path.join(spool_dir,
                                   ".upload-" + secrets.token_hex(8) + ".tmp")
                with open(tmp, "wb") as fh:
                    sink = _CountingSink(fh)
                    ok = mp.read_until(delim, sink)
                files.append((filename, tmp, sink.count))
            else:
                ok = mp.read_until(delim, None)  # no file chosen: discard
        else:
            sink = _BytesSink(limit=1024 * 1024)
            ok = mp.read_until(delim, sink)
            fields.setdefault(name, []).append(
                bytes(sink.data).decode("utf-8", "replace"))
        if not ok:
            break  # body ended mid-part; keep what we have
    return fields


def upload(ctx):
    require_write(ctx)
    spool_dir = active_root(ctx)
    os.makedirs(spool_dir, exist_ok=True)
    files = []   # (filename, temp_path, size) spooled so far
    moved = set()
    try:
        fields = _parse_multipart(ctx, spool_dir, files)
        cur_path = fields.get("cur_path", [""])[0]
        dest = safe_path(ctx, cur_path)
        if not os.path.isdir(dest):
            abort(400, "Upload destination is not a folder")
        pending = []
        for filename, tmp, size in files:
            name = os.path.basename(filename.replace("\\", "/"))
            if not name or name in (".", ".."):
                continue
            pending.append((tmp, name, size))
        if not pending:
            abort(400, "No files received")
        acct = current_account(ctx)
        session_sum = ctx.session.get("session_sum")
        total = 0
        if acct is not None and session_sum is not None:
            # Quota applies: measure the whole batch first; if SessionSum +
            # batch exceeds the quota, abort before saving anything.
            total = sum(size for _tmp, _name, size in pending)
            if session_sum + total > acct.quota:
                abort(400, f"Quota exceeded: SessionSum {human_size(session_sum)} + "
                           f"upload {human_size(total)} exceeds quota "
                           f"{human_size(acct.quota)}")
        saved = 0
        for tmp, name, _size in pending:
            target = unique_dest(os.path.join(dest, name))
            shutil.move(tmp, target)
            moved.add(tmp)
            ensure_thumb(target)  # create its thumbnail right away
            saved += 1
        if session_sum is not None:
            # Uploads raise SessionSum; deletes never lower it.
            ctx.session["session_sum"] = session_sum + total
        if saved == 0:
            abort(400, "No files received")
        return redirect_resp("/?path=" + quote(cur_path))
    finally:
        # Remove any spooled temp files that were not moved into place
        # (quota abort, bad names, malformed body, ...).
        for _filename, tmp, _size in files:
            if tmp not in moved:
                try:
                    os.remove(tmp)
                except OSError:
                    pass


# --- dispatch ---------------------------------------------------------------

ROUTES = {
    "/": {"GET": browse},
    "/view": {"GET": view},
    "/login": {"GET": login, "POST": login},
    "/logout": {"GET": logout},
    "/delete": {"POST": delete},
    "/mkdir": {"POST": mkdir},
    "/move": {"GET": move, "POST": move},
    "/bulk_delete": {"POST": bulk_delete},
    "/bulk_move": {"GET": bulk_move, "POST": bulk_move},
    "/bulk_merge": {"GET": bulk_merge, "POST": bulk_merge},
    "/upload": {"POST": upload},
}


def dispatch(method, target, headers, body_reader, content_length):
    """Route one request. Returns (status, [(header, value)], body) where
    body is bytes or a FileBody. Transport-independent: the HTTP handler
    below and the tests both call this."""
    parsed = urlparse(target)
    path = parsed.path
    query = parse_qs(parsed.query, keep_blank_values=True)
    ctx = Ctx(method, path, query, headers, body_reader, content_length)
    _load_session(ctx)
    try:
        if USERS and path != "/login" and "user" not in ctx.session:
            resp = redirect_resp("/login")
        elif path.startswith("/media/"):
            if method not in ("GET", "HEAD"):
                resp = error_resp(405, "Method not allowed")
            else:
                resp = media(ctx, unquote(path[len("/media/"):]))
        elif path in ROUTES:
            handler = ROUTES[path].get(method)
            if handler is None and method == "HEAD":
                handler = ROUTES[path].get("GET")
            if handler is None:
                resp = error_resp(405, "Method not allowed")
            else:
                resp = handler(ctx)
        else:
            resp = error_resp(404, "Not found")
    except HttpError as e:
        resp = error_resp(e.status, e.message)
    except (BrokenPipeError, ConnectionResetError):
        raise
    except Exception as e:
        resp = error_resp(500, str(e))
    status, resp_headers, body = resp
    if ctx.set_cookie:
        resp_headers = resp_headers + [("Set-Cookie", ctx.set_cookie)]
    return status, resp_headers, body


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive; every reply has a length
    server_version = "MediaServer/1.0"

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def _handle(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            body = b"Chunked request bodies are not supported"
            self.close_connection = True
            self.send_response(411)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        length = 0
        raw_len = self.headers.get("Content-Length")
        if raw_len is not None:
            try:
                length = max(0, int(raw_len))
            except ValueError:
                length = 0
        headers = {k.lower(): v for k, v in self.headers.items()}
        reader = CountingReader(self.rfile, length)
        try:
            status, resp_headers, body = dispatch(
                self.command, self.path, headers, reader, length)
            # Drain any unread request body (early 403/redirect) so the
            # keep-alive connection stays in sync for the next request.
            while reader.remaining > 0:
                if not reader.read(65536):
                    break
            self.send_response(status)
            sent_length = False
            for k, v in resp_headers:
                self.send_header(k, v)
                if k.lower() == "content-length":
                    sent_length = True
            if not sent_length and status not in (204, 304):
                n = body.length if isinstance(body, FileBody) else len(body)
                self.send_header("Content-Length", str(n))
            self.end_headers()
            if self.command == "HEAD" or status in (204, 304):
                return
            if isinstance(body, FileBody):
                with open(body.path, "rb") as fh:
                    fh.seek(body.offset)
                    left = body.length
                    while left > 0:
                        chunk = fh.read(min(262144, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            elif body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


def main():
    global MEDIA_ROOT, USERS, FALLBACK
    ap = argparse.ArgumentParser(
        description=f"Local media server {VERSION} (JPEG/MP4)")
    ap.add_argument("--dir", default=os.environ.get("MEDIA_DIR", "media"),
                    help="media directory to serve (default: ./media or $MEDIA_DIR)")
    ap.add_argument("--host", default="0.0.0.0", help="bind host (default 0.0.0.0 for remote access)")
    ap.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    ap.add_argument("--user", dest="users", action="append", nargs=5, default=[],
                    metavar=("NAME", "PASSWORD", "ROOT", "WRITE", "QUOTA"),
                    help="one user: NAME PASSWORD ROOT WRITE(1/0) QUOTA(bytes, 0=unlimited, "
                         "K/M/G/T allowed); repeat exactly 4 times to enable accounts")
    ap.add_argument("--fallback", nargs=3, default=None,
                    metavar=("ROOT", "WRITE", "QUOTA"),
                    help="fallback account (no login): ROOT WRITE QUOTA; "
                         "used when a valid username logs in with a wrong password")
    args = ap.parse_args()
    MEDIA_ROOT = os.path.realpath(args.dir)
    os.makedirs(MEDIA_ROOT, exist_ok=True)
    try:
        USERS, FALLBACK = parse_accounts(args.users, args.fallback)
    except ValueError as e:
        ap.error(str(e))
    for acct in USERS + ([FALLBACK] if FALLBACK else []):
        os.makedirs(acct.root, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print(f"Media Server {VERSION}", flush=True)
    print(f"Serving {MEDIA_ROOT} on http://{args.host}:{args.port}", flush=True)
    if USERS:
        print("Accounts: " + ", ".join(u.name for u in USERS) + " (+ fallback account)", flush=True)
    print("Open http://<this-machine-ip>:%d from your remote browser." % args.port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
