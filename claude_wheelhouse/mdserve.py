"""A doc opened in the browser (#436): a local HTTP server that renders a doc's markdown as
a full HTML page, and the opener that shows it in the default browser.

The server binds 127.0.0.1 on a random port, started on first use (DocServer.url), and answers
only to a Host of 127.0.0.1 or localhost at that port. Every URL starts with a random
per-process token. It serves only the docs the wheelhouse has published (DocServer.url gives
each a short id), never a path from the request: a doc's page (/<token>/<id>/), its stamp
(?stamp, polled by the page, which reloads when it changes), and, under the doc's own
directory, the pictures (IMAGES) and docs (DOCS, rendered) it links to, resolved through
symlinks and none in a dot directory. No directory listings, and nothing else.

The doc's text comes from `read` (the app's, through the client, so a module's doc stays under
its doc root), called on the server's thread, one read at a time per doc. A stamp poll stats
the doc's file here when that agreed with its last read, and reads it otherwise (--connect:
the daemon's machine's file). The files beside it are read from this machine: with --connect
they're the other machine's paths, so mostly not found. A doc at the top of the home
directory shares every picture and doc under it with whoever holds the token.

Never imports Textual.
"""

import html
import http.server
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from collections.abc import Callable

from markdown_it import MarkdownIt

log = logging.getLogger(__name__)

# pinned, and checked by its hash (SRI): the page's CSP lets this one script in, and no other
MERMAID = "https://cdn.jsdelivr.net/npm/mermaid@13.0.0/dist/mermaid.min.js"
MERMAID_SRI = "sha384-TxQHtmX41zT7+Usuq2Lc2q3Scx8O5jnvSSzQp9Gc4i6ikEsihcZ8gi3eLehP3b5F"
POLL_MS = 1000   # how often the page asks whether its doc has changed

# GitHub-like, light and dark by the browser's preference
CSS = """
:root { color-scheme: light dark; --fg: #1f2328; --bg: #ffffff; --muted: #59636e; --line: #d1d9e0;
        --code: #f6f8fa; --link: #0969da; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #f0f6fc; --bg: #0d1117; --muted: #9198a1; --line: #3d444d; --code: #151b23; --link: #4493f8; }
}
body { margin: 0; background: var(--bg); color: var(--fg); font: 16px/1.5 -apple-system, BlinkMacSystemFont,
       "Segoe UI", "Noto Sans", Helvetica, Arial, sans-serif; }
main { max-width: 980px; margin: 0 auto; padding: 32px 45px; }
.meta { color: var(--muted); font-size: 13px; border-bottom: 1px solid var(--line); padding-bottom: 8px; }
.warn { border-left: 4px solid #d29922; padding: 4px 12px; }
a { color: var(--link); text-decoration: none; } a:hover { text-decoration: underline; }
h1, h2 { border-bottom: 1px solid var(--line); padding-bottom: .3em; }
h1, h2, h3, h4 { margin: 24px 0 16px; font-weight: 600; line-height: 1.25; }
code, pre { font: 85% ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", monospace; }
code { background: var(--code); padding: .2em .4em; border-radius: 6px; }
pre { background: var(--code); padding: 16px; overflow: auto; border-radius: 6px; line-height: 1.45; }
pre code { background: none; padding: 0; font-size: 100%; }
blockquote { margin: 0; padding: 0 1em; color: var(--muted); border-left: .25em solid var(--line); }
table { border-collapse: collapse; display: block; overflow: auto; margin: 16px 0; }
th, td { border: 1px solid var(--line); padding: 6px 13px; } th { font-weight: 600; }
tr:nth-child(2n) { background: var(--code); }
img { max-width: 100%; } hr { border: 0; height: .25em; background: var(--line); }
li.task { list-style: none; } li.task input { margin: 0 .3em 0 -1.4em; }
pre.mermaid { background: none; text-align: center; }
"""

# raw HTML in a doc is shown as text (html off), and the CSP lets no script run but the page's own
MD = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable(["table", "strikethrough"])
TASK = re.compile(r"<li>(\n?<p>)?\[([ xX])\] ")   # tight and loose lists
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}
DOCS = {".md", ".markdown"}


def fence(renderer, tokens, idx, options, env) -> str:
    """A fenced block as markdown-it renders it, but a mermaid fence as <pre class="mermaid">
    holding its source alone, escaped, as mermaid's script reads it."""
    token = tokens[idx]
    if token.info.strip().lower() == "mermaid":
        return f'<pre class="mermaid">{html.escape(token.content, quote=False)}</pre>\n'
    return renderer.fence(tokens, idx, options, env)


MD.add_render_rule("fence", fence)


def to_html(md: str) -> str:
    """A doc's markdown as HTML: GitHub's tables, strikethrough and task lists, and mermaid
    fences for the mermaid script to draw."""
    return TASK.sub(lambda m: f'<li class="task">{m[1] or ""}<input type="checkbox" disabled'
                              f'{" checked" if m[2] != " " else ""}> ', MD.render(md))


def page(title: str, path: str, md: str, stamp: str | None, nonce: str, warn: str = "") -> str:
    """A doc's whole page: its title, its path, a warning if any, the doc, and the script
    that reloads it when its stamp changes (none without one), and draws its mermaid
    diagrams, if it has any."""
    body = to_html(md)
    mermaid = (f'<script src="{MERMAID}" integrity="{MERMAID_SRI}" crossorigin="anonymous"></script>'
               f'<script nonce="{nonce}">mermaid.initialize({{startOnLoad: false, theme: '
               'matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "default"}); '
               'mermaid.run({querySelector: "pre.mermaid"});</script>'
               if '<pre class="mermaid">' in body else "")
    js_stamp = json.dumps(stamp).replace("</", "<\\/")
    poll = (f'<script nonce="{nonce}">const stamp = {js_stamp}; setInterval(async () => {{ try {{'
            f' const r = await fetch("?stamp"); if (r.ok && (await r.text()) !== stamp) location.reload();'
            f' }} catch (e) {{}} }}, {POLL_MS});</script>' if stamp is not None else "")
    warning = f'<p class="warn">{html.escape(warn)}</p>' if warn else ""
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><style>{CSS}</style></head>'
            f'<body><main><p class="meta">{html.escape(path)}</p>{warning}{body}</main>{mermaid}{poll}</body></html>')


def csp(nonce: str) -> str:
    return (f"default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
            f"script-src 'nonce-{nonce}' {MERMAID}; connect-src 'self'")


def under(root: str, rel: str) -> str | None:
    """rel's file under root, resolved through symlinks: its real path, if it's a regular file
    still under root, in no dot directory and no dotfile, and a picture or a doc; else None."""
    root = os.path.realpath(root)
    real = os.path.realpath(os.path.join(root, *[p for p in rel.split("/") if p]))
    inside = os.path.relpath(real, root)
    if inside == "." or inside.startswith("..") or any(p.startswith(".") for p in inside.split(os.sep)):
        return None
    if os.path.splitext(real)[1].lower() not in IMAGES | DOCS or not os.path.isfile(real):
        return None
    return real


def local_stamp(path: str | None) -> str | None:
    """A file's stamp as the hub and docroots give it (mtime_ns:size), stat'd here; None if
    it can't be (gone, or on the other machine with --connect)."""
    try:
        st = os.stat(path) if path else None
    except OSError:
        return None
    return f"{st.st_mtime_ns}:{st.st_size}" if st else None


class Busy(Exception):
    """A doc already being read, with nothing read of it yet (DocServer.read_once)."""


class Jobs:
    """Reads that land later (the app's read_off), at most one under way per key: a call while
    one is under way waits for that one, never starting another, so a hung daemon holds one
    job per doc however many polls time out. `start(key, landed, failed)` starts one."""

    def __init__(self, start: Callable[[tuple, Callable, Callable], None], wait: float):
        self.start, self.wait = start, wait
        self.under_way: dict[tuple, dict] = {}
        self.lock = threading.Lock()

    def read(self, key: tuple):
        """The key's read, as its job lands; TimeoutError after `wait`, the job left under
        way; the job's error raised if it failed."""
        with self.lock:
            job, fresh = self.under_way.get(key), False
            if job is None:
                job, fresh = self.under_way.setdefault(key, {"done": threading.Event()}), True

        def end(**outcome) -> None:
            job.update(outcome)
            with self.lock:
                self.under_way.pop(key, None)
            job["done"].set()
        if fresh:
            self.start(key, lambda value: end(value=value), lambda error: end(error=error))
        if not job["done"].wait(self.wait):
            raise TimeoutError(key)
        if "error" in job:
            raise job["error"]
        return job.get("value")


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        log.debug("doc server: a request failed", exc_info=True)   # a tab closed mid-write: not the terminal's


class DocServer:
    """The docs published to the browser, and the server that shows them. `read(key)` gives
    a published doc as {title, path, text, stamp, warn}, or None if it can't be shown; it is
    called on the server's thread."""

    def __init__(self, read: Callable[[tuple], dict | None]):
        self.read = read
        self.token = secrets.token_urlsafe(16)
        self.ids: dict[tuple, str] = {}
        self.keys: dict[str, tuple] = {}
        self.paths: dict[str, str] = {}   # each doc's file, if stat'ing it here agreed with its read: what a poll stats
        self.reading: set[tuple] = set()   # the docs being read now: one read at a time each (read_once)
        self.last: dict[tuple, dict | None] = {}   # each doc as last read
        self.port = 0
        self.server: Server | None = None
        self.lock = threading.Lock()

    def url(self, key: tuple) -> str:
        """The doc's page, the server started if it isn't yet, the doc published if it isn't."""
        with self.lock:
            if key not in self.ids:
                self.ids[key] = id_ = secrets.token_urlsafe(6)
                self.keys[id_] = key
            if self.server is None:
                self.server = Server(("127.0.0.1", 0), self.handler())
                self.port = self.server.server_port
                threading.Thread(target=self.server.serve_forever, name="doc-server", daemon=True).start()
            return f"http://127.0.0.1:{self.port}/{self.token}/{self.ids[key]}/"

    def close(self) -> None:
        with self.lock:
            if self.server is not None:
                self.server.shutdown()
                self.server.server_close()
                self.server = None

    def respond(self, target: str, host: str | None) -> tuple[int, str, bytes, str]:
        """A request's (status, content type, body, nonce): a published doc's page or stamp,
        or a picture or doc under its directory; 404 for anything else, and for a Host that
        isn't this server's (a DNS rebinding)."""
        missing = (404, "text/plain", b"Not found", "")
        if host not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            return missing
        parsed = urllib.parse.urlsplit(target)
        parts = urllib.parse.unquote(parsed.path).split("/", 3)   # "", token, id, rest
        if len(parts) < 4 or not secrets.compare_digest(parts[1].encode(), self.token.encode()) \
                or parts[2] not in self.keys:
            return missing
        id_ = parts[2]
        if parts[3] == "" and parsed.query == "stamp" and (stamp := local_stamp(self.paths.get(id_))):
            return 200, "text/plain", stamp.encode(), ""
        doc = self.read_once(self.keys[id_])
        if doc is None:
            return missing
        if local_stamp(doc["path"]) == str(doc["stamp"]):   # this machine's file is the one read
            self.paths[id_] = doc["path"]
        else:   # another machine's (--connect), or changed since: polls read it
            self.paths.pop(id_, None)
        if parts[3] == "":
            if parsed.query == "stamp":
                return 200, "text/plain", str(doc["stamp"]).encode(), ""
            nonce = secrets.token_urlsafe(12)
            text = page(doc["title"], doc["path"], doc["text"], str(doc["stamp"]), nonce, doc.get("warn", ""))
            return 200, "text/html; charset=utf-8", text.encode(), nonce
        found = under(os.path.dirname(doc["path"]), parts[3])
        if found is None:
            return missing
        if os.path.splitext(found)[1].lower() in DOCS:   # a doc it links to, rendered too, but not followed
            with open(found, encoding="utf-8", errors="replace") as f:
                nonce = secrets.token_urlsafe(12)
                text = page(os.path.basename(found), found, f.read(), None, nonce)
            return 200, "text/html; charset=utf-8", text.encode(), nonce
        with open(found, "rb") as f:
            return 200, mimetypes.guess_type(found)[0] or "application/octet-stream", f.read(), ""

    def read_once(self, key: tuple) -> dict | None:
        """read(key), one at a time per doc: a request while it's being read gets the last read,
        or Busy (a 503) if there's none yet, so a hung daemon holds one read per doc, not a
        queue of them."""
        with self.lock:
            if key in self.reading:
                if key in self.last:
                    return self.last[key]
                raise Busy(key)
            self.reading.add(key)
        try:
            doc = self.last[key] = self.read(key)
            return doc
        finally:
            with self.lock:
                self.reading.discard(key)

    def handler(self):
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    status, kind, body, nonce = server.respond(self.path, self.headers.get("Host"))
                except Exception:   # the app gone, its read timed out, the file unreadable
                    log.debug("doc server: %s unavailable", self.path, exc_info=True)
                    status, kind, body, nonce = 503, "text/plain", b"Unavailable", ""
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                if nonce:
                    self.send_header("Content-Security-Policy", csp(nonce))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass   # the TUI owns the terminal

        return Handler


def open_url(url: str) -> bool:
    """The URL in the default browser, by platform: macOS's `open`, Windows' os.startfile, and
    elsewhere (Linux, WSL among it) `open`, else `xdg-open`, else Python's webbrowser. False
    if nothing opened it; an OSError if the program couldn't start."""
    if sys.platform == "win32":
        os.startfile(url)
        return True
    for program in ("open",) if sys.platform == "darwin" else ("open", "xdg-open"):
        if found := shutil.which(program):
            subprocess.Popen([found, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return True
    return webbrowser.open(url)
