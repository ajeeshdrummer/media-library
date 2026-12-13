"""Media Library: a free, screen-reader friendly site with an admin panel.

Public page at /, admin panel at /admin.
Files live in Vercel Blob; the item list is a small JSON file in the same store.
"""

import hashlib
import hmac
import html
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from flask import Flask, Response, abort, redirect, request, session

INDEX_PATH = "library/index.json"
MAX_UPLOAD = 4_000_000
LOCAL_DIR = os.environ.get("LIBRARY_LOCAL_DIR", "").strip()
IST = timezone(timedelta(hours=5, minutes=30))

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()


def clean_blob_token(raw):
    """Accept a bare token or a whole .env line pasted from Vercel's store page."""
    value = (raw or "").strip()
    for _ in range(4):
        before = value
        if value.lower().startswith("export "):
            value = value[7:].strip()
        if value.startswith("BLOB_READ_WRITE_TOKEN="):
            value = value.split("=", 1)[1].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1].strip()
        if value == before:
            break
    return value


BLOB_TOKEN = clean_blob_token(
    os.environ.get("BLOB_READ_WRITE_TOKEN") or os.environ.get("VERCEL_BLOB_READ_WRITE_TOKEN")
)
if BLOB_TOKEN:
    os.environ["BLOB_READ_WRITE_TOKEN"] = BLOB_TOKEN

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or hashlib.sha256(
    ("media-library-secret:" + ADMIN_PASSWORD + ":v1").encode("utf-8")
).hexdigest()
app.config["MAX_CONTENT_LENGTH"] = 5_000_000
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True

DEFAULT_SITE = {
    "title": "Ajeesh Media Library",
    "about": "Photos, audio, PDFs and video links. Every item has a download button and a contact button.",
    "whatsapp": "919633997151",
    "email": "",
}

# ---------------------------------------------------------------- storage


def storage_ready():
    return bool(LOCAL_DIR) or bool(BLOB_TOKEN)


def _local_file(pathname):
    return os.path.join(LOCAL_DIR, pathname)


def store_put(pathname, data, content_type, overwrite=False):
    """Save bytes. Returns (url, download_url)."""
    if LOCAL_DIR:
        dest = _local_file(pathname)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(data)
        url = "/local/" + pathname
        return url, url + "?download=1"
    from vercel.blob.sync import put_blob

    result = put_blob(
        pathname,
        data,
        access="public",
        content_type=content_type,
        add_random_suffix=False,
        allow_overwrite=overwrite,
    )
    return result.url, result.download_url


def store_get(pathname):
    """Read bytes, or None when the file does not exist."""
    if LOCAL_DIR:
        path = _local_file(pathname)
        if not os.path.exists(path):
            return None
        with open(path, "rb") as fh:
            return fh.read()
    from vercel.blob.sync import BlobNotFoundError, get_blob

    try:
        return get_blob(pathname, access="public").body
    except BlobNotFoundError:
        return None


def store_delete(url):
    if not url:
        return
    if LOCAL_DIR:
        path = _local_file(url.split("/local/", 1)[-1].split("?")[0])
        try:
            os.remove(path)
        except OSError:
            pass
        return
    from vercel.blob.sync import delete_blob

    try:
        delete_blob(url)
    except Exception:
        pass


# ---------------------------------------------------------------- index

_cache = {"data": None, "ts": 0.0}


def load_index(force=False):
    now = time.time()
    if not force and _cache["data"] is not None and now - _cache["ts"] < 20:
        return _cache["data"]
    raw = store_get(INDEX_PATH)
    data = {}
    if raw:
        try:
            loaded = json.loads(raw.decode("utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except ValueError:
            data = {}
    site = dict(DEFAULT_SITE)
    saved_site = data.get("site")
    if isinstance(saved_site, dict):
        for key in DEFAULT_SITE:
            if isinstance(saved_site.get(key), str):
                site[key] = saved_site[key]
    items = data.get("items")
    if not isinstance(items, list):
        items = []
    clean = [it for it in items if isinstance(it, dict) and it.get("id")]
    result = {"site": site, "items": clean}
    _cache["data"] = result
    _cache["ts"] = now
    return result


def save_index(data):
    body = json.dumps(
        {"site": data["site"], "items": data["items"]}, ensure_ascii=False, indent=1
    ).encode("utf-8")
    store_put(INDEX_PATH, body, "application/json", overwrite=True)
    _cache["data"] = data
    _cache["ts"] = time.time()


# ---------------------------------------------------------------- helpers

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac"}
DOC_EXT = {".pdf"}
MIME_BY_EXT = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic",
    ".heif": "image/heif", ".bmp": "image/bmp",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".wav": "audio/wav", ".ogg": "audio/ogg", ".oga": "audio/ogg",
    ".opus": "audio/ogg", ".flac": "audio/flac",
    ".pdf": "application/pdf",
}
KIND_LABEL = {"photo": "Photo", "audio": "Audio", "pdf": "PDF", "video": "Video"}

YT_RE = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|shorts/|embed/|live/|v/))([A-Za-z0-9_-]{11})"
)


def esc(value):
    return html.escape(str(value or ""), quote=True)


def youtube_id(text):
    text = (text or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    match = YT_RE.search(text)
    return match.group(1) if match else None


def classify(filename, content_type):
    ext = os.path.splitext(filename or "")[1].lower()
    content_type = (content_type or "").lower()
    if ext in IMAGE_EXT or content_type.startswith("image/"):
        return "photo", ext
    if ext in AUDIO_EXT or content_type.startswith("audio/"):
        return "audio", ext
    if ext in DOC_EXT or content_type == "application/pdf":
        return "pdf", ext
    return None, ext


def human_size(size):
    try:
        size = int(size)
    except (TypeError, ValueError):
        return ""
    if size >= 1_000_000:
        return "%.1f MB" % (size / 1_000_000.0)
    if size >= 1000:
        return "%d KB" % max(1, round(size / 1000.0))
    return "%d bytes" % size


def human_date(iso_text):
    try:
        moment = datetime.fromisoformat(iso_text)
    except (TypeError, ValueError):
        return ""
    return "%d %s %d" % (moment.day, moment.strftime("%b"), moment.year)


def new_id():
    return uuid.uuid4().hex[:10]


def digits_only(value):
    return re.sub(r"\D", "", value or "")


def safe_filename(name):
    base = os.path.basename(name or "file")
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-._")
    return base[:60] or "file"


# ---------------------------------------------------------------- layout

CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0; padding: 0 0 4rem; background: #000; color: #fff;
  font: 1.125rem/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
}
.wrap { max-width: 46rem; margin: 0 auto; padding: 0 1.1rem; }
a { color: #ffe14d; text-decoration: underline; text-underline-offset: 3px; }
a:hover { color: #fff; }
a:focus-visible, button:focus-visible, input:focus-visible, textarea:focus-visible {
  outline: 4px solid #6fd8ff; outline-offset: 3px;
}
a:focus, button:focus { outline: 4px solid #6fd8ff; outline-offset: 3px; }
.skip { position: absolute; left: -9999px; top: 0; }
.skip:focus { left: .75rem; top: .75rem; position: fixed; z-index: 10;
  background: #ffe14d; color: #000; padding: .7rem 1rem; border-radius: 8px; font-weight: 700; }
header.site { border-bottom: 2px solid #444; padding: 1.4rem 0 1rem; }
h1 { font-size: 1.7rem; line-height: 1.25; margin: .2rem 0 .6rem; }
h2 { font-size: 1.3rem; line-height: 1.3; margin: 0 0 .5rem; }
p { margin: .6rem 0; }
.lede { color: #e2e2e2; font-size: 1.05rem; }
.count { color: #e2e2e2; margin: 1.4rem 0 0; }
.card { border: 2px solid #4a4a4a; border-radius: 14px; padding: 1.1rem; margin: 1.4rem 0; background: #0a0a0a; }
.desc { color: #ededed; }
.meta { color: #cfcfcf; font-size: 1rem; margin: .4rem 0 .9rem; }
.btn {
  display: inline-block; min-height: 50px; padding: .8rem 1.15rem; margin: .35rem .5rem .35rem 0;
  background: #ffe14d; color: #000; font-weight: 700; font-size: 1.05rem;
  text-decoration: none; border: 2px solid #ffe14d; border-radius: 12px;
}
.btn:hover { background: #fff; color: #000; }
.btn.secondary { background: #000; color: #ffe14d; }
.btn.secondary:hover { background: #1a1a1a; color: #fff; }
.btn.danger { background: #ff6b6b; border-color: #ff6b6b; color: #000; }
img.photo { display: block; width: auto; max-width: 100%; height: auto; border-radius: 10px; margin: .8rem 0; border: 1px solid #333; }
img.thumb { display: block; max-width: 100%; height: auto; border-radius: 10px; margin: .4rem 0; border: 1px solid #333; }
audio { width: 100%; margin: .8rem 0; }
form { margin: 1rem 0; }
label { display: block; font-weight: 700; margin: 1.3rem 0 .4rem; }
input[type=text], input[type=password], input[type=email], textarea, select {
  width: 100%; font: inherit; padding: .85rem; background: #111; color: #fff;
  border: 2px solid #767676; border-radius: 10px;
}
textarea { min-height: 7rem; }
.hint { color: #cfcfcf; font-size: 1rem; margin: .3rem 0 0; }
.fieldset { border: 2px solid #4a4a4a; border-radius: 12px; padding: 1rem; margin: 1.4rem 0; }
.fieldset legend { font-weight: 700; padding: 0 .4rem; }
.status { min-height: 1.6rem; font-weight: 700; color: #ffe14d; }
.err { border-left: 8px solid #ff6b6b; background: #2b0000; padding: 1rem; margin: 1.2rem 0; border-radius: 10px; }
.ok { border-left: 8px solid #4cd964; background: #00260f; padding: 1rem; margin: 1.2rem 0; border-radius: 10px; }
ul.items { list-style: none; padding: 0; margin: 1rem 0; }
ul.items > li { border-bottom: 2px solid #333; padding: 1rem 0; }
footer.site { border-top: 2px solid #444; margin-top: 2.5rem; padding: 1.2rem 0; color: #cfcfcf; font-size: 1rem; }
.topnav { padding: .9rem 1.1rem; border-bottom: 2px solid #333; }
.topnav a { margin-right: 1.1rem; display: inline-block; padding: .5rem .1rem; font-weight: 700; }
.rowlinks a { display: inline-block; padding: .6rem 0; margin-right: 1.6rem; font-weight: 700; }
"""


def page(title, body, admin=False):
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="dark">\n'
        "<title>%s</title>\n<style>%s</style>\n</head>\n<body>\n"
        '<a class="skip" href="#main">Skip to main content</a>\n%s<main id="main" class="wrap">\n%s\n</main>\n'
        "</body>\n</html>\n"
    ) % (esc(title), CSS, admin_nav() if admin else "", body)


def admin_nav():
    return (
        '<nav class="topnav wrap" aria-label="Admin"><a href="/admin">Admin home</a>'
        '<a href="/admin/new">Add item</a><a href="/admin/settings">Settings</a>'
        '<a href="/">Public site</a><a href="/admin/logout">Log out</a></nav>\n'
    )


def no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


STORAGE_MISSING_BODY = (
    "<h1>The Blob token is not set yet</h1>"
    "<p>The site has nowhere to keep its files, because the Blob token is not set yet. "
    "In Vercel, open your project, tap Settings, then Environment Variables. Add a variable "
    "named <strong>BLOB_READ_WRITE_TOKEN</strong> and paste the token from your Blob store "
    "page. Then open the Deployments tab, tap the newest deployment, and tap Redeploy.</p>"
)


def storage_missing():
    return no_store(
        Response(
            page("Blob token not set", STORAGE_MISSING_BODY, admin=is_admin()),
            status=503,
            mimetype="text/html",
        )
    )


def require_storage(view):
    def wrapper(*args, **kwargs):
        if not storage_ready():
            return storage_missing()
        return view(*args, **kwargs)

    wrapper.__name__ = view.__name__
    return wrapper


# ---------------------------------------------------------------- public


def item_card(item, site):
    title = item.get("title") or "Untitled"
    kind = item.get("type") or ""
    out = ['<article class="card">', "<h2>%s</h2>" % esc(title)]
    description = item.get("description") or ""
    if description:
        out.append('<p class="desc">%s</p>' % esc(description).replace("\n", "<br>"))
    meta_bits = [KIND_LABEL.get(kind, "Item")]
    if item.get("size"):
        meta_bits.append(human_size(item["size"]))
    if item.get("created"):
        meta_bits.append(human_date(item["created"]))
    out.append('<p class="meta">%s</p>' % esc(" | ".join(meta_bits)))

    if kind == "photo" and item.get("url"):
        out.append('<img class="photo" src="%s" alt="%s">' % (esc(item["url"]), esc(title)))
    elif kind == "audio" and item.get("url"):
        out.append(
            '<audio controls preload="none" src="%s">'
            "Your browser cannot play this audio here. Use the download button below."
            "</audio>" % esc(item["url"])
        )
    elif kind == "video" and item.get("youtube"):
        yid = esc(item["youtube"])
        out.append(
            '<p><a href="https://www.youtube.com/watch?v=%s">'
            '<img class="thumb" src="https://i.ytimg.com/vi/%s/hqdefault.jpg" alt=""></a></p>'
            % (yid, yid)
        )

    out.append('<p class="actions">')
    if kind == "video" and item.get("youtube"):
        out.append(
            '<a class="btn" href="https://www.youtube.com/watch?v=%s">Watch &quot;%s&quot; on YouTube</a>'
            % (esc(item["youtube"]), esc(title))
        )
    elif item.get("download_url"):
        label = "Download &quot;%s&quot; (%s, %s)" % (
            esc(title),
            esc(KIND_LABEL.get(kind, "file")),
            esc(human_size(item.get("size")) or "file"),
        )
        out.append('<a class="btn" href="%s">%s</a>' % (esc(item["download_url"]), label))

    number = digits_only(site.get("whatsapp"))
    if number:
        text = quote('Hello, I saw "%s" on your website.' % title)
        out.append(
            '<a class="btn secondary" href="https://wa.me/%s?text=%s">WhatsApp about &quot;%s&quot;</a>'
            % (number, text, esc(title))
        )
    email = (site.get("email") or "").strip()
    if email:
        subject = quote('About "%s" on your website' % title)
        out.append(
            '<a class="btn secondary" href="mailto:%s?subject=%s">Email about &quot;%s&quot;</a>'
            % (esc(email), subject, esc(title))
        )
    out.append("</p>")
    out.append("</article>")
    return "\n".join(out)


@app.route("/")
@require_storage
def public_home():
    try:
        data = load_index()
    except Exception:
        app.logger.exception("library storage failed")
        body = (
            "<h1>The library cannot load right now</h1>"
            "<p>Please try again in a minute. If you are the owner, open the admin page "
            "to see the error message.</p>"
        )
        return Response(page("Library unavailable", body), status=503, mimetype="text/html")

    site = data["site"]
    items = sorted(data["items"], key=lambda it: it.get("created") or "", reverse=True)
    parts = [
        '<header class="site"><div class="wrap"><h1>%s</h1>' % esc(site["title"]),
    ]
    if site.get("about"):
        parts.append('<p class="lede">%s</p>' % esc(site["about"]))
    parts.append("</div></header>")
    parts.append('<div class="wrap">')
    if not items:
        parts.append('<p class="count">Nothing has been added yet.</p>')
    else:
        parts.append(
            '<p class="count">%d %s</p>'
            % (len(items), "item" if len(items) == 1 else "items")
        )
        for item in items:
            parts.append(item_card(item, site))
    parts.append('<footer class="site"><p>%s</p></footer>' % esc(site["title"]))
    parts.append("</div>")
    response = Response(page(site["title"], "\n".join(parts)), mimetype="text/html")
    response.headers["Cache-Control"] = "public, max-age=30"
    return response


@app.route("/local/<path:name>")
def local_file(name):
    if not LOCAL_DIR:
        abort(404)
    path = _local_file(name)
    if not os.path.isfile(path):
        abort(404)
    content_type = "application/octet-stream"
    ext = os.path.splitext(path)[1].lower()
    content_type = MIME_BY_EXT.get(ext, content_type)
    with open(path, "rb") as fh:
        data = fh.read()
    response = Response(data, mimetype=content_type)
    if request.args.get("download"):
        response.headers["Content-Disposition"] = (
            'attachment; filename="%s"' % os.path.basename(path)
        )
    return response


@app.route("/healthz")
def healthz():
    return Response("ok", mimetype="text/plain")


# ---------------------------------------------------------------- admin auth


def is_admin():
    return bool(session.get("admin"))


def require_admin(view):
    def wrapper(*args, **kwargs):
        if not is_admin():
            return redirect("/admin/login", code=303)
        return view(*args, **kwargs)

    wrapper.__name__ = view.__name__
    return wrapper


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if not ADMIN_PASSWORD:
        body = (
            "<h1>Admin password is not set</h1>"
            "<p>In Vercel, open your project, go to Settings, then Environment Variables, and add "
            "<strong>ADMIN_PASSWORD</strong> with a password you choose. Then open the Deployments "
            "tab and redeploy the newest deployment.</p>"
        )
        return no_store(Response(page("Admin setup needed", body), status=503, mimetype="text/html"))
    error = ""
    if request.method == "POST":
        given = request.form.get("password", "")
        if hmac.compare_digest(given, ADMIN_PASSWORD):
            session["admin"] = True
            return redirect("/admin", code=303)
        time.sleep(0.5)
        error = '<p class="err" role="alert">That password is not right. Please try again.</p>'
    body = (
        "<h1>Admin login</h1>%s"
        '<form method="post" action="/admin/login">'
        '<label for="password">Password</label>'
        '<input type="password" id="password" name="password" autocomplete="current-password" required>'
        '<p><button class="btn" type="submit">Log in</button></p>'
        "</form>"
        '<p><a href="/">Back to the public site</a></p>' % error
    )
    return no_store(Response(page("Admin login", body), mimetype="text/html"))


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect("/admin/login", code=303)


# ---------------------------------------------------------------- admin pages

UPLOAD_JS = """
(function () {
  var form = document.getElementById('item-form');
  if (!form) { return; }
  var statusBox = document.getElementById('status');
  var fileInput = document.getElementById('file');
  var saveButton = document.getElementById('save');
  var LIMIT = 4000000;

  function say(text) { statusBox.textContent = text; }
  function megabytes(bytes) { return (bytes / 1000000).toFixed(1) + ' MB'; }
  function newName(name) { return name.replace(/\\.[^.]+$/, '') + '.jpg'; }

  function compress(file, done) {
    var url = URL.createObjectURL(file);
    var image = new Image();
    image.onload = function () {
      var width = image.naturalWidth;
      var height = image.naturalHeight;
      var max = 2000;
      if (width > max || height > max) {
        var scale = Math.min(max / width, max / height);
        width = Math.round(width * scale);
        height = Math.round(height * scale);
      }
      var canvas = document.createElement('canvas');
      canvas.width = width;
      canvas.height = height;
      canvas.getContext('2d').drawImage(image, 0, 0, width, height);
      URL.revokeObjectURL(url);
      if (!canvas.toBlob) { done(null); return; }
      canvas.toBlob(function (blob) { done(blob); }, 'image/jpeg', 0.85);
    };
    image.onerror = function () { URL.revokeObjectURL(url); done(null); };
    image.src = url;
  }

  function send(blob) {
    var data = new FormData(form);
    if (blob) {
      data.delete('file');
      data.append('file', blob, newName(fileInput.files[0].name));
    }
    say('Uploading. Please wait.');
    var request = new XMLHttpRequest();
    request.open('POST', form.getAttribute('action') || window.location.href);
    request.upload.onprogress = function (event) {
      if (event.lengthComputable) {
        say('Uploading: ' + Math.round((event.loaded / event.total) * 100) + ' percent.');
      }
    };
    request.onload = function () {
      if (request.status >= 200 && request.status < 400) {
        say('Saved. Loading the admin page.');
        window.location.href = '/admin?saved=1';
        return;
      }
      if (request.status === 413) {
        say('That file is too big. The limit is 4 MB.');
      } else if (request.status === 400 && request.responseText) {
        document.open();
        document.write(request.responseText);
        document.close();
        return;
      } else {
        say('Upload failed with code ' + request.status + '. Please try again.');
      }
      saveButton.disabled = false;
    };
    request.onerror = function () {
      say('Upload failed. Check your internet connection and try again.');
      saveButton.disabled = false;
    };
    request.send(data);
  }

  form.addEventListener('submit', function (event) {
    if (!window.FormData || !window.XMLHttpRequest) { return; }
    var file = fileInput && fileInput.files && fileInput.files[0];
    var link = document.getElementById('youtube');
    if (!file && link && !link.value.trim()) {
      event.preventDefault();
      say('Add a photo, audio or PDF file, or paste a YouTube link.');
      return;
    }
    event.preventDefault();
    saveButton.disabled = true;
    var isImage = file && (/^image\\//.test(file.type) || /\\.(jpe?g|png|heic|heif|webp|gif)$/i.test(file.name));
    if (isImage) {
      say('Preparing the photo.');
      compress(file, function (blob) {
        if (blob) { send(blob); return; }
        if (file.size > LIMIT) {
          say('That photo is ' + megabytes(file.size) + ' and could not be shrunk. The limit is 4 MB.');
          saveButton.disabled = false;
          return;
        }
        send(null);
      });
      return;
    }
    if (file && file.size > LIMIT) {
      say('That file is ' + megabytes(file.size) + '. The limit is 4 MB. Please choose a smaller file.');
      saveButton.disabled = false;
      return;
    }
    send(null);
  });
})();
"""


def item_form(item, action, error="", mode="new"):
    title = item.get("title") or ""
    description = item.get("description") or ""
    youtube = item.get("youtube") or ""
    parts = ["<h1>%s</h1>" % ("Add a new item" if mode == "new" else "Edit item")]
    if error:
        parts.append('<p class="err" role="alert">%s</p>' % esc(error))
    parts.append(
        '<form id="item-form" method="post" enctype="multipart/form-data" action="%s">' % esc(action)
    )
    parts.append('<p id="status" class="status" role="status" aria-live="polite"></p>')
    parts.append('<label for="title">Title</label>')
    parts.append(
        '<input type="text" id="title" name="title" value="%s" required '
        'aria-describedby="title-hint">' % esc(title)
    )
    parts.append('<p class="hint" id="title-hint">A short name for this item.</p>')
    parts.append('<label for="description">Description</label>')
    parts.append(
        '<textarea id="description" name="description" aria-describedby="description-hint">%s</textarea>'
        % esc(description)
    )
    parts.append('<p class="hint" id="description-hint">A sentence or two about this item.</p>')

    if mode == "new":
        parts.append('<fieldset class="fieldset"><legend>File</legend>')
        parts.append('<label for="file">Photo, audio file or PDF</label>')
        parts.append(
            '<input type="file" id="file" name="file" accept="image/*,audio/*,application/pdf" '
            'aria-describedby="file-hint">'
        )
        parts.append(
            '<p class="hint" id="file-hint">Up to 4 MB. Photos are shrunk automatically. '
            'Leave this empty if you are adding a YouTube video.</p>'
        )
        parts.append("</fieldset>")

    if mode == "edit" and item.get("type") != "video":
        parts.append(
            '<p class="hint">The file for this item cannot be changed here. To use a different '
            'file, delete this item and add it again.</p>'
        )
    show_video = mode == "new" or item.get("type") == "video"
    if show_video:
        parts.append('<fieldset class="fieldset"><legend>Video</legend>')
        parts.append('<label for="youtube">YouTube link</label>')
        parts.append(
            '<input type="text" id="youtube" name="youtube" inputmode="url" value="%s" '
            'aria-describedby="youtube-hint">' % esc(youtube)
        )
        parts.append(
            '<p class="hint" id="youtube-hint">Paste a YouTube link for a video. '
            'Leave it empty when you add a file.</p>'
        )
        parts.append("</fieldset>")
    parts.append('<p><button class="btn" type="submit" id="save">Save item</button></p>')
    parts.append("</form>")
    parts.append('<p><a href="/admin">Back to the admin home</a></p>')
    parts.append("<script>%s</script>" % UPLOAD_JS)
    return "\n".join(parts)


@app.route("/admin")
@require_admin
@require_storage
def admin_home():
    try:
        data = load_index()
    except Exception as exc:
        body = (
            "<h1>Admin</h1>"
            '<p class="err" role="alert">The library file could not be read. '
            "The storage said: %s</p>" % esc(repr(exc))
        )
        return no_store(Response(page("Admin", body, admin=True), status=500, mimetype="text/html"))
    items = sorted(data["items"], key=lambda it: it.get("created") or "", reverse=True)
    total = sum(int(it.get("size") or 0) for it in items)
    parts = ["<h1>Admin</h1>"]
    if request.args.get("saved"):
        parts.append('<p class="ok" role="status">Saved.</p>')
    if request.args.get("deleted"):
        parts.append('<p class="ok" role="status">Item deleted.</p>')
    parts.append(
        '<p class="count">%d %s. About %s used of the free 1 GB.</p>'
        % (len(items), "item" if len(items) == 1 else "items", esc(human_size(total) or "0 bytes"))
    )
    parts.append('<p><a class="btn" href="/admin/new">Add a new item</a></p>')
    if not items:
        parts.append("<p>No items yet.</p>")
    else:
        parts.append('<ul class="items">')
        for item in items:
            parts.append(
                '<li><h2>%s</h2><p class="meta">%s | %s | %s</p>'
                '<p class="rowlinks"><a href="/admin/edit/%s">Edit</a> '
                '<a href="/admin/delete/%s">Delete</a></p></li>'
                % (
                    esc(item.get("title") or "Untitled"),
                    esc(KIND_LABEL.get(item.get("type"), "Item")),
                    esc(human_size(item.get("size")) or "link"),
                    esc(human_date(item.get("created"))),
                    esc(item["id"]),
                    esc(item["id"]),
                )
            )
        parts.append("</ul>")
    return no_store(Response(page("Admin", "\n".join(parts), admin=True), mimetype="text/html"))


@app.route("/admin/new", methods=["GET", "POST"])
@require_admin
@require_storage
def admin_new():
    if request.method == "GET":
        return no_store(
            Response(page("Add item", item_form({}, "/admin/new"), admin=True), mimetype="text/html")
        )

    title = (request.form.get("title") or "").strip()
    description = (request.form.get("description") or "").strip()
    link_text = (request.form.get("youtube") or "").strip()
    upload = request.files.get("file")
    has_file = bool(upload and upload.filename)

    def fail(message):
        item = {"title": title, "description": description, "youtube": link_text}
        return no_store(
            Response(
                page("Add item", item_form(item, "/admin/new", message), admin=True),
                status=400,
                mimetype="text/html",
            )
        )

    if not title:
        return fail("A title is needed.")
    if has_file and link_text:
        return fail("Use either a file or a YouTube link, not both.")
    if not has_file and not link_text:
        return fail("Add a photo, audio or PDF file, or paste a YouTube link.")

    data = load_index(force=True)
    item = {
        "id": new_id(),
        "title": title,
        "description": description,
        "created": datetime.now(IST).replace(microsecond=0).isoformat(),
    }

    if has_file:
        raw = upload.read()
        if len(raw) > MAX_UPLOAD:
            return fail("That file is %s. The limit is 4 MB." % human_size(len(raw)))
        if not raw:
            return fail("That file is empty. Please choose another file.")
        kind, ext = classify(upload.filename, upload.mimetype)
        if not kind:
            return fail(
                "That file type is not supported. Use a photo (JPG, PNG), an audio file (MP3, M4A) "
                "or a PDF."
            )
        if ext not in MIME_BY_EXT:
            ext = {"photo": ".jpg", "audio": ".mp3", "pdf": ".pdf"}[kind]
        content_type = MIME_BY_EXT.get(ext) or (upload.mimetype or "application/octet-stream")
        pathname = "media/%s%s" % (item["id"], ext)
        url, download_url = store_put(pathname, raw, content_type)
        item.update(
            {
                "type": kind,
                "url": url,
                "download_url": download_url,
                "size": len(raw),
                "filename": safe_filename(upload.filename),
                "mime": content_type,
            }
        )
    else:
        video = youtube_id(link_text)
        if not video:
            return fail("That does not look like a YouTube link. Copy the link again and paste it.")
        item.update({"type": "video", "youtube": video, "url": "", "download_url": ""})

    data["items"].append(item)
    save_index(data)
    return redirect("/admin?saved=1", code=303)


@app.route("/admin/edit/<item_id>", methods=["GET", "POST"])
@require_admin
@require_storage
def admin_edit(item_id):
    data = load_index(force=True)
    item = next((it for it in data["items"] if it.get("id") == item_id), None)
    if not item:
        abort(404)

    if request.method == "GET":
        body = item_form(dict(item), "/admin/edit/%s" % item_id, mode="edit")
        return no_store(Response(page("Edit item", body, admin=True), mimetype="text/html"))

    title = (request.form.get("title") or "").strip()
    description = (request.form.get("description") or "").strip()
    link_text = (request.form.get("youtube") or "").strip()
    if not title:
        body = item_form(
            {"title": title, "description": description, "youtube": link_text},
            "/admin/edit/%s" % item_id,
            "A title is needed.",
            mode="edit",
        )
        return no_store(Response(page("Edit item", body, admin=True), status=400, mimetype="text/html"))

    item["title"] = title
    item["description"] = description
    if item.get("type") == "video":
        video = youtube_id(link_text)
        if not video:
            body = item_form(
                {"title": title, "description": description, "youtube": link_text},
                "/admin/edit/%s" % item_id,
                "That does not look like a YouTube link.",
                mode="edit",
            )
            return no_store(
                Response(page("Edit item", body, admin=True), status=400, mimetype="text/html")
            )
        item["youtube"] = video
    save_index(data)
    return redirect("/admin?saved=1", code=303)


@app.route("/admin/delete/<item_id>", methods=["GET", "POST"])
@require_admin
@require_storage
def admin_delete(item_id):
    data = load_index(force=True)
    item = next((it for it in data["items"] if it.get("id") == item_id), None)
    if not item:
        abort(404)
    if request.method == "POST":
        data["items"] = [it for it in data["items"] if it.get("id") != item_id]
        save_index(data)
        store_delete(item.get("url"))
        return redirect("/admin?deleted=1", code=303)
    body = (
        "<h1>Delete this item?</h1>"
        '<p class="desc">%s</p><p class="meta">%s</p>'
        '<form method="post" action="/admin/delete/%s">'
        '<button class="btn danger" type="submit">Yes, delete it</button></form>'
        '<p><a href="/admin">No, keep it</a></p>'
        % (
            esc(item.get("title") or "Untitled"),
            esc(KIND_LABEL.get(item.get("type"), "Item")),
            esc(item_id),
        )
    )
    return no_store(Response(page("Delete item", body, admin=True), mimetype="text/html"))


@app.route("/admin/settings", methods=["GET", "POST"])
@require_admin
@require_storage
def admin_settings():
    data = load_index(force=True)
    site = data["site"]
    message = ""
    if request.method == "POST":
        site["title"] = (request.form.get("title") or "").strip() or DEFAULT_SITE["title"]
        site["about"] = (request.form.get("about") or "").strip()
        site["whatsapp"] = digits_only(request.form.get("whatsapp") or "")
        site["email"] = (request.form.get("email") or "").strip()
        save_index(data)
        message = '<p class="ok" role="status">Settings saved.</p>'
    body = (
        "<h1>Settings</h1>%s"
        '<form method="post" action="/admin/settings">'
        '<label for="title">Site name</label>'
        '<input type="text" id="title" name="title" value="%s">'
        '<label for="about">Intro text</label>'
        '<textarea id="about" name="about" aria-describedby="about-hint">%s</textarea>'
        '<p class="hint" id="about-hint">Shown under the site name on the public page.</p>'
        '<label for="whatsapp">WhatsApp number for the contact button</label>'
        '<input type="text" id="whatsapp" name="whatsapp" inputmode="tel" value="%s" '
        'aria-describedby="whatsapp-hint">'
        '<p class="hint" id="whatsapp-hint">With country code, for example 919633997151. '
        'Leave empty to hide the WhatsApp button.</p>'
        '<label for="email">Email for the contact button</label>'
        '<input type="email" id="email" name="email" value="%s" aria-describedby="email-hint">'
        '<p class="hint" id="email-hint">Leave empty to hide the email button.</p>'
        '<p><button class="btn" type="submit">Save settings</button></p>'
        "</form>"
        % (
            message,
            esc(site.get("title")),
            esc(site.get("about")),
            esc(site.get("whatsapp")),
            esc(site.get("email")),
        )
    )
    return no_store(Response(page("Settings", body, admin=True), mimetype="text/html"))


@app.errorhandler(404)
def not_found(_error):
    body = (
        "<h1>Page not found</h1>"
        '<p>That page does not exist. Go to the <a href="/">public site</a> '
        'or the <a href="/admin">admin page</a>.</p>'
    )
    return Response(page("Page not found", body), status=404, mimetype="text/html")


@app.errorhandler(500)
def server_error(_error):
    body = (
        "<h1>Something went wrong</h1>"
        '<p>Please try again. If you are the owner, go back to the '
        '<a href="/admin">admin page</a>.</p>'
    )
    return Response(page("Something went wrong", body), status=500, mimetype="text/html")


@app.errorhandler(413)
def too_large(_error):
    body = (
        "<h1>That file is too big</h1>"
        "<p>The free plan accepts files up to 4 MB. Please choose a smaller file.</p>"
        '<p><a href="/admin/new">Back to the form</a></p>'
    )
    return Response(page("File too big", body, admin=True), status=413, mimetype="text/html")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8000")), debug=False)
